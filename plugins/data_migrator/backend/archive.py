"""纯极速本地归档与跨区摆渡格式 (.dogarc) 原子读写与校验 (archive.py).

设计铁律：
1. 格式：目录结构含 manifest.json + 分片 RFC-4180 CSV（支持 gzip / none / zstd 识别）；
2. 原子落盘：先写 .tmp 临时文件 -> flush + fsync -> os.replace 原子重命名，绝不留下残缺伪成功文件；
3. 自描述与完整性：manifest.json 记录来源方言、完整列定义、主键、索引、脱敏留痕与每片 SHA-256。
"""

from __future__ import annotations

import csv
import datetime
import gzip
import hashlib
import io
import json
import os
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple


ARCHIVE_FORMAT_VERSION = 1
VALID_COMPRESSIONS = ("none", "gzip", "zstd")


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp_path = f"{path}.tmp"
    data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    with open(tmp_path, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def resolve_builtin_compression(requested: str) -> str:
    """内置纯 Python 引擎对 zstd 平滑降级为 gzip（Rust Sidecar 可原生启用 zstd）."""
    comp = str(requested or "gzip").strip().lower()
    if comp == "none":
        return "none"
    if comp == "zstd":
        try:
            import zstandard  # type: ignore # noqa: F401
            return "zstd"
        except Exception:
            return "gzip"
    return "gzip"


def write_csv_shard_atomic(
    archive_dir: str,
    table_slug: str,
    shard_idx: int,
    headers: Sequence[str],
    row_batches: Iterable[Sequence[Sequence[Any]]],
    *,
    compression: str = "gzip",
) -> Dict[str, Any]:
    """原子写出单个分片 CSV 文件，返回精确行数、字节数与 SHA-256 校验码."""
    os.makedirs(archive_dir, exist_ok=True)
    eff_comp = resolve_builtin_compression(compression)
    ext = ".csv" if eff_comp == "none" else (".csv.zst" if eff_comp == "zstd" else ".csv.gz")
    filename = f"{table_slug}__shard_{shard_idx:05d}{ext}"
    final_path = os.path.join(archive_dir, filename)
    tmp_path = f"{final_path}.tmp"

    rows_written = 0
    try:
        if eff_comp == "gzip":
            with open(tmp_path, "wb") as raw_fh:
                with gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, compresslevel=5) as gz_fh:
                    text_fh = io.TextIOWrapper(gz_fh, encoding="utf-8", newline="")
                    writer = csv.writer(text_fh)
                    writer.writerow(list(headers))
                    for batch in row_batches:
                        for row in batch:
                            writer.writerow(["" if v is None else str(v) for v in row])
                            rows_written += 1
                    text_fh.flush()
                raw_fh.flush()
                os.fsync(raw_fh.fileno())
        else:
            with open(tmp_path, "w", encoding="utf-8", newline="") as text_fh:
                writer = csv.writer(text_fh)
                writer.writerow(list(headers))
                for batch in row_batches:
                    for row in batch:
                        writer.writerow(["" if v is None else str(v) for v in row])
                        rows_written += 1
                text_fh.flush()
                os.fsync(text_fh.fileno())

        os.replace(tmp_path, final_path)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
        raise

    size_bytes = os.path.getsize(final_path)
    digest = _sha256_file(final_path)
    return {
        "shard_idx": shard_idx,
        "file": filename,
        "compression": eff_comp,
        "rows": rows_written,
        "bytes": size_bytes,
        "sha256": digest,
    }


def write_archive_manifest(
    archive_dir: str,
    *,
    source_db_type: str,
    source_name: str,
    tables_meta: List[Dict[str, Any]],
) -> Dict[str, Any]:
    manifest = {
        "format_version": ARCHIVE_FORMAT_VERSION,
        "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "source_db_type": source_db_type,
        "source_name": source_name,
        "tables": tables_meta,
    }
    manifest_path = os.path.join(archive_dir, "manifest.json")
    _atomic_write_json(manifest_path, manifest)
    return manifest


def inspect_archive(archive_dir: str, *, verify_checksums: bool = False) -> Dict[str, Any]:
    """解析并校验本地 .dogarc 归档目录，返回自描述表清单与完整性状态."""
    abs_dir = os.path.abspath(str(archive_dir or "").strip())
    manifest_path = os.path.join(abs_dir, "manifest.json")
    if not os.path.isfile(manifest_path):
        raise ValueError(f"归档目录中未找到 manifest.json: {abs_dir}")
    with open(manifest_path, "r", encoding="utf-8") as fh:
        manifest = json.load(fh)

    tables = manifest.get("tables") or []
    checksum_ok = True
    missing_files: List[str] = []
    for tbl in tables:
        for sh in tbl.get("shards") or []:
            fpath = os.path.join(abs_dir, str(sh.get("file") or ""))
            if not os.path.isfile(fpath):
                checksum_ok = False
                missing_files.append(str(sh.get("file") or ""))
                continue
            if verify_checksums and sh.get("sha256"):
                if _sha256_file(fpath) != sh["sha256"]:
                    checksum_ok = False
    return {
        "archive_dir": abs_dir,
        "format_version": manifest.get("format_version", 1),
        "created_at": manifest.get("created_at", ""),
        "source_db_type": manifest.get("source_db_type", ""),
        "source_name": manifest.get("source_name", ""),
        "tables": tables,
        "checksum_ok": checksum_ok,
        "missing_files": missing_files,
    }


def iter_archive_shard_batches(
    archive_dir: str,
    shard_info: Dict[str, Any],
    *,
    batch_size: int = 2000,
    verify_sha256: bool = True,
) -> Iterator[Tuple[List[str], List[List[Any]]]]:
    """流式读取单个 .dogarc CSV 分片文件（严格遵循 RFC-4180 引号与字段内换行语义）."""
    fpath = os.path.join(os.path.abspath(archive_dir), str(shard_info.get("file") or ""))
    if not os.path.isfile(fpath):
        raise FileNotFoundError(f"归档分片文件不存在: {fpath}")
    if verify_sha256 and shard_info.get("sha256"):
        if _sha256_file(fpath) != shard_info["sha256"]:
            raise ValueError(f"归档分片校验失败 (SHA-256 不匹配): {shard_info.get('file')}")

    comp = str(shard_info.get("compression") or "").lower()
    if not comp:
        if fpath.endswith(".gz"):
            comp = "gzip"
        elif fpath.endswith(".zst"):
            comp = "zstd"
        else:
            comp = "none"

    safe_bs = max(100, int(batch_size or 2000))

    def _yield_from_text_stream(text_fh: Any) -> Iterator[Tuple[List[str], List[List[Any]]]]:
        reader = csv.reader(text_fh)
        headers = next(reader, None)
        if not headers:
            return
        buf: List[List[Any]] = []
        for row in reader:
            buf.append([None if v == "" else v for v in row])
            if len(buf) >= safe_bs:
                yield headers, buf
                buf = []
        if buf:
            yield headers, buf

    if comp == "gzip":
        with gzip.open(fpath, "rt", encoding="utf-8", newline="") as fh:
            yield from _yield_from_text_stream(fh)
    elif comp == "none":
        with open(fpath, "r", encoding="utf-8", newline="") as fh:
            yield from _yield_from_text_stream(fh)
    else:
        raise RuntimeError("当前分片采用 Zstd 压缩，请启用 Rust Sidecar 引擎或安装 zstandard 解压")
