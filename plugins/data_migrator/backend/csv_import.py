"""高速本地大 CSV 探查、智能列映射、安全托管上传与内置多连接并行导入引擎 (csv_import.py).

核心设计原则：
1. 极速低开销探查：仅读取文件前 256 KB 即可完成编码、分隔符、压缩格式、表头、数据类型与总行数估算（50 GB CSV 亦可 <20ms 完成）；
2. 零拷贝大文件直读：支持操作系统原生文件选择器直取本地磁盘路径（零上传拷贝），同时兼容小/中文件流式分块上传至 Layer 2 私有隔离目录（对外仅暴露不透明 `@csv_upload:` 令牌，严禁泄露私有物理路径）；
3. 双轨极速写入：优先由 Rust Sidecar 执行零解析/多核解析直灌；内置纯 Python 回退通道同样对华为 DWS/PGSQL 启用多连接并发 `COPY FROM STDIN` 大窗口提交，对星环 Inceptor 启用多线程 `InceptorTableWriteState` 超向量批量写。
"""

from __future__ import annotations

import codecs
import csv
import datetime
import difflib
import gzip
import io
import os
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

from .compare_bridge import clean_ident
from .db_session import open_writable_conn
from .diagnostics import extract_exception_diagnostics, sanitize_diagnostic_text
from .engines.base import BaseProtocolAdapter, CancelToken, JobAbortedError
from .engines.pg_dws import (
    _COPY_EXPERT_BUF_SIZE,
    _StreamingCopyCommitReader,
    _copy_expert_buffered,
    _ensure_standard_conforming_strings,
    _format_pg_csv_cell,
    _is_copy_syntax_error,
)
from .masking import compile_row_transformer, has_active_masking, render_sql_variables
from .type_mapper import normalize_dialect, qualify_table, quote_ident

CSV_UPLOAD_TOKEN_PREFIX = "@csv_upload:"
CSV_INSPECT_SAMPLE_BYTES = 256 * 1024
CSV_MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB streaming upload cap (larger files use local path zero-copy)
CSV_MAX_PREVIEW_ROWS = 20
CSV_MAX_TYPE_SAMPLE_ROWS = 500

_TOKEN_RE = re.compile(r"^[a-f0-9]{16,32}$")
_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9_\u4e00-\u9fff.-]+")
_IDENT_PREFIX_RE = re.compile(r"^(?:ods|dwd|dws|ads|dim|tmp|stg|src|tgt|col|fld|f|c|t|v)_", re.IGNORECASE)
_NON_WORD_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")
_COMMENT_NOISE_RE = re.compile(r"[\s_\-:：（）()\[\]【】,.，。/\\]+")

_INT_RE = re.compile(r"^-?(?:0|[1-9]\d*)$")
_LEADING_ZERO_CODE_RE = re.compile(r"^0\d+$")
_DEC_RE = re.compile(r"^-?\d+\.\d+$")
_DATE_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TS_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:?\d{2})?$")
_BOOL_VALS = frozenset({"true", "false"})

_DELIMITER_CANDIDATES: Tuple[str, ...] = (",", "\t", "|", ";", "\x01")
_DELIMITER_LABELS: Dict[str, str] = {
    ",": "逗号 (,)",
    "\t": "制表符 (Tab)",
    "|": "竖线 (|)",
    ";": "分号 (;)",
    "\x01": "Hive SOH (\\x01)",
}


def _safe_filename(name: str) -> str:
    base = os.path.basename(str(name or "import.csv").replace("\\", "/")).strip()
    cleaned = _SAFE_SLUG_RE.sub("_", base).strip("._") or "import.csv"
    return cleaned[:120]


def make_table_slug_from_filename(filename: str) -> str:
    base = os.path.basename(str(filename or "csv_table").replace("\\", "/"))
    for ext in (".csv.gz", ".csv.zst", ".tsv.gz", ".tsv.zst", ".csv", ".tsv", ".txt", ".dat", ".gz", ".zst"):
        if base.lower().endswith(ext):
            base = base[: -len(ext)]
            break
    slug = re.sub(r"[^a-zA-Z0-9_]+", "_", base).strip("_").lower()
    if not slug:
        return "csv_import_table"
    if slug[0].isdigit():
        slug = f"t_{slug}"
    return slug[:60]


def _resolve_upload_dir(store: Any) -> str:
    priv_db = str(getattr(store, "private_db_path", "") or "").strip()
    if priv_db:
        base = os.path.dirname(os.path.abspath(priv_db))
    else:
        data_dir = str(getattr(store, "data_dir", "") or "").strip()
        base = os.path.abspath(data_dir) if data_dir else os.path.join(os.path.expanduser("~"), ".dataog_tmp")
    udir = os.path.join(base, "data_migrator_csv_uploads")
    os.makedirs(udir, exist_ok=True)
    return udir


def _sweep_stale_uploads(upload_dir: str, max_age_sec: int = 48 * 3600) -> None:
    now = time.time()
    try:
        for entry in os.scandir(upload_dir):
            if not entry.is_file():
                continue
            try:
                if (now - entry.stat().st_mtime) > max_age_sec:
                    os.remove(entry.path)
            except Exception:
                pass
    except Exception:
        pass


def save_uploaded_csv_fileobj(store: Any, filename: str, file_obj: Any) -> Dict[str, Any]:
    """流式分块将上传的 CSV 落盘至 Layer 2 私有隔离目录，返回不透明 `@csv_upload:` 令牌（严禁泄露物理路径）."""
    udir = _resolve_upload_dir(store)
    _sweep_stale_uploads(udir)
    safe_name = _safe_filename(filename)
    token = uuid.uuid4().hex[:24]
    final_path = os.path.join(udir, f"{token}__{safe_name}")
    tmp_path = f"{final_path}.tmp"
    total_bytes = 0
    try:
        with open(tmp_path, "wb") as out:
            while True:
                chunk = file_obj.read(1024 * 1024)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > CSV_MAX_UPLOAD_BYTES:
                    raise ValueError(
                        "上传文件超过 2 GB 上限；更大文件请直接使用「选择本地文件」或粘贴本机路径零拷贝直读"
                    )
                out.write(chunk)
            out.flush()
        if total_bytes <= 0:
            raise ValueError("上传的 CSV 文件为空")
        os.replace(tmp_path, final_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
    return {
        "upload_token": f"{CSV_UPLOAD_TOKEN_PREFIX}{token}",
        "display_name": safe_name,
        "file_size_bytes": total_bytes,
    }


def resolve_csv_file_path(store: Any, raw_path: str) -> Tuple[str, str, bool]:
    """解析本地文件路径或 `@csv_upload:<token>`，返回 `(abs_path, display_name, is_managed_upload)`."""
    raw = str(raw_path or "").strip()
    if not raw:
        raise ValueError("请先选择或填写待导入的本地 CSV 文件路径")
    if raw.startswith(CSV_UPLOAD_TOKEN_PREFIX):
        tok = raw[len(CSV_UPLOAD_TOKEN_PREFIX) :].strip()
        if not _TOKEN_RE.match(tok):
            raise ValueError("无效的托管 CSV 上传令牌")
        udir = _resolve_upload_dir(store)
        real_base = os.path.realpath(udir)
        prefix = f"{tok}__"
        with os.scandir(udir) as entries:
            for entry in entries:
                if entry.is_file() and entry.name.startswith(prefix):
                    real_p = os.path.realpath(entry.path)
                    if real_p.startswith(real_base + os.sep):
                        disp = entry.name[len(prefix) :] or "uploaded.csv"
                        return real_p, disp, True
        raise ValueError("上传的临时 CSV 文件已过期或不存在，请重新选择文件")

    expanded = os.path.expanduser(raw.strip('"').strip("'"))
    abs_p = os.path.abspath(expanded)
    if not os.path.isfile(abs_p):
        raise ValueError(f"未找到 CSV 文件：{os.path.basename(abs_p) or raw}")
    return abs_p, os.path.basename(abs_p) or "import.csv", False


def sanitize_csv_source_label(raw_path: str, display_name: str = "") -> str:
    if display_name:
        return os.path.basename(str(display_name).replace("\\", "/")) or "import.csv"
    raw = str(raw_path or "").strip()
    if raw.startswith(CSV_UPLOAD_TOKEN_PREFIX):
        return "uploaded.csv"
    return os.path.basename(raw.replace("\\", "/")) or "import.csv"


def browse_local_csv_file() -> Dict[str, Any]:
    """调起本机操作系统原生文件选择框（零拷贝获取大 CSV 真实磁盘路径，支持 Windows / macOS / Linux）."""
    if os.name == "nt":
        return _browse_windows_csv()
    if sys.platform == "darwin":
        return _browse_macos_csv()
    return _browse_linux_csv()


def _browse_windows_csv() -> Dict[str, Any]:
    import ctypes
    from ctypes import wintypes

    class OPENFILENAMEW(ctypes.Structure):
        _fields_ = [
            ("lStructSize", wintypes.DWORD),
            ("hwndOwner", wintypes.HWND),
            ("hInstance", wintypes.HINSTANCE),
            ("lpstrFilter", wintypes.LPCWSTR),
            ("lpstrCustomFilter", wintypes.LPWSTR),
            ("nMaxCustFilter", wintypes.DWORD),
            ("nFilterIndex", wintypes.DWORD),
            ("lpstrFile", wintypes.LPWSTR),
            ("nMaxFile", wintypes.DWORD),
            ("lpstrFileTitle", wintypes.LPWSTR),
            ("nMaxFileTitle", wintypes.DWORD),
            ("lpstrInitialDir", wintypes.LPCWSTR),
            ("lpstrTitle", wintypes.LPCWSTR),
            ("Flags", wintypes.DWORD),
            ("nFileOffset", wintypes.WORD),
            ("nFileExtension", wintypes.WORD),
            ("lpstrDefExt", wintypes.LPCWSTR),
            ("lCustData", wintypes.LPARAM),
            ("lpfnHook", wintypes.LPVOID),
            ("lpTemplateName", wintypes.LPCWSTR),
            ("pvReserved", wintypes.LPVOID),
            ("dwReserved", wintypes.DWORD),
            ("FlagsEx", wintypes.DWORD),
        ]

    buf = ctypes.create_unicode_buffer(4096)
    flt = "CSV / 文本数据文件 (*.csv;*.tsv;*.txt;*.dat;*.gz;*.zst)\0*.csv;*.tsv;*.txt;*.dat;*.gz;*.zst\0所有文件 (*.*)\0*.*\0\0"
    ofn = OPENFILENAMEW()
    ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
    ofn.lpstrFilter = flt
    ofn.lpstrFile = ctypes.cast(buf, wintypes.LPWSTR)
    ofn.nMaxFile = len(buf)
    ofn.lpstrTitle = "选择本地大 CSV 数据文件（零拷贝直读）"
    # OFN_FILEMUSTEXIST (0x1000) | OFN_PATHMUSTEXIST (0x800) | OFN_NOCHANGEDIR (0x8)
    ofn.Flags = 0x00001000 | 0x00000800 | 0x00000008
    ok = ctypes.windll.comdlg32.GetOpenFileNameW(ctypes.byref(ofn))  # type: ignore[attr-defined]
    if ok:
        picked = str(buf.value or "").strip()
        return {"ok": True, "cancelled": not bool(picked), "file_path": picked}
    return {"ok": True, "cancelled": True, "file_path": ""}


def _browse_macos_csv() -> Dict[str, Any]:
    script = (
        'try\n'
        '  set f to choose file with prompt "选择要导入的 CSV 数据文件（零拷贝直读）"\n'
        '  return POSIX path of f\n'
        'on error number -128\n'
        '  return "__CANCELLED__"\n'
        'end try\n'
    )
    proc = subprocess.run(
        ["osascript", "-e", script],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    out = (proc.stdout or "").strip()
    if proc.returncode != 0:
        raise RuntimeError(f"无法打开 macOS 文件选择器：{(proc.stderr or out)[:200]}")
    if not out or out == "__CANCELLED__":
        return {"ok": True, "cancelled": True, "file_path": ""}
    return {"ok": True, "cancelled": False, "file_path": out}


def _browse_linux_csv() -> Dict[str, Any]:
    for cmd in (
        ["zenity", "--file-selection", "--title=选择要导入的 CSV 数据文件"],
        ["kdialog", "--getopenfilename", os.path.expanduser("~"), "*.csv *.tsv *.txt *.gz *.zst"],
    ):
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
            if proc.returncode == 0 and (proc.stdout or "").strip():
                return {"ok": True, "cancelled": False, "file_path": proc.stdout.strip()}
            if proc.returncode == 1:
                return {"ok": True, "cancelled": True, "file_path": ""}
        except FileNotFoundError:
            continue
    raise RuntimeError("当前桌面环境未安装系统文件选择组件，请直接粘贴本地 CSV 路径或点击上传文件")


def normalize_delimiter_input(raw: Any) -> str:
    s = str(raw if raw is not None else "auto")
    low = s.strip().lower()
    if low in ("", "auto"):
        return "auto"
    if low in ("\\t", "tab", "tsv"):
        return "\t"
    if low in ("\\x01", "\\001", "soh", "hive"):
        return "\x01"
    if low == "space":
        return " "
    return s[0]


def normalize_encoding_input(raw: Any) -> str:
    s = str(raw or "auto").strip().lower().replace("_", "-")
    if s in ("", "auto"):
        return "auto"
    if s in ("utf8", "utf-8"):
        return "utf-8"
    if s in ("utf-8-sig", "utf8-bom", "utf-8-bom"):
        return "utf-8-sig"
    if s in ("gbk", "gb2312", "cp936", "gb18030"):
        return "gb18030"
    if s in ("utf-16", "utf16", "utf-16le", "utf-16-le"):
        return "utf-16le"
    if s in ("utf-16be", "utf-16-be"):
        return "utf-16be"
    if s in ("latin1", "iso-8859-1", "windows-1252", "cp1252"):
        return "latin1"
    return "utf-8"


def detect_compression(abs_path: str, requested: str = "auto") -> str:
    req = str(requested or "auto").strip().lower()
    if req in ("none", "gzip", "zstd"):
        return req
    try:
        with open(abs_path, "rb") as fh:
            magic = fh.read(4)
        if magic[:2] == b"\x1f\x8b":
            return "gzip"
        if magic[:4] == b"\x28\xb5\x2f\xfd":
            return "zstd"
    except Exception:
        pass
    low = abs_path.lower()
    if low.endswith(".gz"):
        return "gzip"
    if low.endswith(".zst"):
        return "zstd"
    return "none"


def _read_decompressed_sample(abs_path: str, compression: str, max_bytes: int = CSV_INSPECT_SAMPLE_BYTES) -> Tuple[bytes, bool]:
    """读取前 `max_bytes` 字节解压样本，返回 `(sample_bytes, reached_eof)`."""
    if compression == "gzip":
        with gzip.open(abs_path, "rb") as fh:
            data = fh.read(max_bytes + 1)
            return data[:max_bytes], len(data) <= max_bytes
    if compression == "zstd":
        try:
            import zstandard  # type: ignore

            with open(abs_path, "rb") as raw_fh:
                dctx = zstandard.ZstdDecompressor()
                with dctx.stream_reader(raw_fh) as reader:
                    data = reader.read(max_bytes + 1)
                    return data[:max_bytes], len(data) <= max_bytes
        except ImportError:
            # 尝试使用本机 zstd CLI 或提示启用 Rust Sidecar
            try:
                proc = subprocess.Popen(
                    ["zstd", "-dc", abs_path],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                assert proc.stdout is not None
                data = proc.stdout.read(max_bytes + 1)
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except Exception:
                    proc.kill()
                if data:
                    return data[:max_bytes], len(data) <= max_bytes
            except Exception:
                pass
            raise ValueError("探测 .zst 压缩 CSV 需要本机安装 zstandard 或启用 Rust Sidecar 引擎")
    with open(abs_path, "rb") as fh:
        data = fh.read(max_bytes + 1)
        return data[:max_bytes], len(data) <= max_bytes


def _detect_encoding_from_sample(sample: bytes) -> str:
    if sample.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    if sample.startswith(codecs.BOM_UTF16_LE):
        return "utf-16le"
    if sample.startswith(codecs.BOM_UTF16_BE):
        return "utf-16be"
    # 剥离样本尾部可能被截断的最多 3 字节多字节字符
    for trim in range(4):
        view = sample[: len(sample) - trim] if trim else sample
        try:
            view.decode("utf-8", errors="strict")
            return "utf-8"
        except UnicodeDecodeError:
            continue
    for trim in range(4):
        view = sample[: len(sample) - trim] if trim else sample
        try:
            view.decode("gb18030", errors="strict")
            return "gb18030"
        except UnicodeDecodeError:
            continue
    return "latin1"


def _decode_sample_text(sample: bytes, encoding: str, reached_eof: bool) -> str:
    enc = normalize_encoding_input(encoding)
    if enc == "auto":
        enc = _detect_encoding_from_sample(sample)
    if enc == "utf-8-sig":
        raw = sample[3:] if sample.startswith(codecs.BOM_UTF8) else sample
        py_enc = "utf-8"
    elif enc == "utf-16le":
        raw = sample[2:] if sample.startswith(codecs.BOM_UTF16_LE) else sample
        if len(raw) % 2 == 1:
            raw = raw[:-1]
        py_enc = "utf-16-le"
    elif enc == "utf-16be":
        raw = sample[2:] if sample.startswith(codecs.BOM_UTF16_BE) else sample
        if len(raw) % 2 == 1:
            raw = raw[:-1]
        py_enc = "utf-16-be"
    else:
        raw = sample
        py_enc = enc

    text = raw.decode(py_enc, errors="replace")
    # 未读到 EOF 时裁掉最后一行残缺记录，防止误判列数或截断类型推断
    if not reached_eof:
        last_nl = text.rfind("\n")
        if last_nl > 0:
            text = text[: last_nl + 1]
    return text


def _detect_delimiter(sample_text: str, quote_char: str = '"', skip_rows: int = 0) -> str:
    lines = [ln for ln in sample_text.splitlines()[skip_rows : skip_rows + 32] if ln.strip()]
    if not lines:
        return ","
    probe_text = "\n".join(lines[:25])
    best_delim = ","
    best_score = -1.0
    for delim in _DELIMITER_CANDIDATES:
        try:
            kwargs: Dict[str, Any] = {"delimiter": delim}
            if quote_char:
                kwargs["quotechar"] = quote_char
            else:
                kwargs["quoting"] = csv.QUOTE_NONE
            rows = list(csv.reader(io.StringIO(probe_text), **kwargs))
        except Exception:
            continue
        widths = [len(r) for r in rows if r]
        if not widths:
            continue
        max_w = max(widths)
        if max_w <= 1:
            score = 0.1 if delim == "," else 0.0
        else:
            # 众数宽度占比越高、且宽度 > 1 得分越高
            mode_w = max(set(widths), key=widths.count)
            consistency = widths.count(mode_w) / len(widths)
            score = consistency * 100.0 + min(mode_w, 60) * 0.5
            if delim == ",":
                score += 0.25
        if score > best_score:
            best_score = score
            best_delim = delim
    return best_delim


def _infer_has_header(rows: Sequence[Sequence[str]]) -> bool:
    if len(rows) < 2:
        return True
    first = [str(c or "").strip() for c in rows[0]]
    second = [str(c or "").strip() for c in rows[1]]
    if not first or any(not c for c in first):
        return False
    # 如果第一行存在重复列名或大多数单元格像纯数值/日期，则更可能无表头
    if len(set(c.lower() for c in first)) < len(first):
        return False

    def _looks_data_literal(v: str) -> bool:
        if not v:
            return False
        return bool(_INT_RE.match(v) or _DEC_RE.match(v) or _DATE_ISO_RE.match(v) or _TS_ISO_RE.match(v))

    first_data_cnt = sum(1 for v in first if _looks_data_literal(v))
    second_data_cnt = sum(1 for v in second if _looks_data_literal(v))
    if first_data_cnt == 0:
        return True
    if first_data_cnt >= max(1, len(first) // 2) and second_data_cnt >= first_data_cnt:
        return False
    return True


def _infer_column_type(values: Sequence[str]) -> Tuple[str, int]:
    """从采样文本值推断安全高保真类型（严格保留前导零编码与金融高精度 DECIMAL）."""
    non_empty = [v for v in values if v != ""]
    max_len = max((len(v) for v in non_empty), default=0)
    if not non_empty:
        return "VARCHAR(255)", 0

    all_int = True
    all_dec = True
    all_date = True
    all_ts = True
    all_bool = True
    max_int_digits = 0
    max_dec_scale = 0
    min_int_v = 0
    max_int_v = 0

    for raw in non_empty:
        v = raw.strip()
        if not v:
            continue
        low = v.lower()
        if all_bool and low not in _BOOL_VALS:
            all_bool = False
        if all_date and not _DATE_ISO_RE.match(v):
            all_date = False
        if all_ts and not (_TS_ISO_RE.match(v) or _DATE_ISO_RE.match(v)):
            all_ts = False
        # 前导零字符串（如 00123 / 机构号 / 邮编）绝不误判为整数或小数！
        if _LEADING_ZERO_CODE_RE.match(v):
            all_int = False
            all_dec = False
        if all_int:
            if _INT_RE.match(v) and len(v.lstrip("-")) <= 18:
                iv = int(v)
                if iv < min_int_v:
                    min_int_v = iv
                if iv > max_int_v:
                    max_int_v = iv
            else:
                all_int = False
        if all_dec:
            if _DEC_RE.match(v):
                ip, sp = v.lstrip("-").split(".", 1)
                max_int_digits = max(max_int_digits, len(ip))
                max_dec_scale = max(max_dec_scale, len(sp))
            elif _INT_RE.match(v) and len(v.lstrip("-")) <= 24:
                max_int_digits = max(max_int_digits, len(v.lstrip("-")))
            else:
                all_dec = False

    if all_bool:
        return "BOOLEAN", max_len
    if all_date:
        return "DATE", max_len
    if all_ts:
        return "TIMESTAMP", max_len
    if all_int:
        if -2147483648 <= min_int_v and max_int_v <= 2147483647:
            return "INTEGER", max_len
        return "BIGINT", max_len
    if all_dec and max_dec_scale > 0:
        scale = min(10, max(2, max_dec_scale))
        prec = min(38, max(18, max_int_digits + scale + 4))
        return f"DECIMAL({prec},{scale})", max_len
    if max_len > 1000:
        return "TEXT", max_len
    safe_len = max(64, min(4000, ((max_len * 2 + 31) // 32) * 32))
    return f"VARCHAR({safe_len})", max_len


def _parse_null_values_opt(raw: Any) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = [p.strip() for p in raw.split(",") if p.strip()]
        return parts
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw if str(x) != ""]
    return []


def inspect_csv_file(
    store: Any,
    file_path: str,
    *,
    encoding: str = "auto",
    delimiter: str = "auto",
    quote_char: str = '"',
    escape_char: str = "",
    has_header: Optional[bool] = None,
    skip_rows: int = 0,
    null_values: Optional[Sequence[str]] = None,
    empty_as_null: bool = True,
    trim_whitespace: bool = False,
    compression: str = "auto",
) -> Dict[str, Any]:
    """仅读取前 256 KB 瞬时探查本地大 CSV 文件结构、编码、分隔符、样本预览与推断列定义."""
    abs_path, display_name, is_managed = resolve_csv_file_path(store, file_path)
    file_size = os.path.getsize(abs_path)
    eff_comp = detect_compression(abs_path, compression)
    sample_bytes, reached_eof = _read_decompressed_sample(abs_path, eff_comp, CSV_INSPECT_SAMPLE_BYTES)
    if not sample_bytes:
        raise ValueError(f"CSV 文件为空：{display_name}")

    req_enc = normalize_encoding_input(encoding)
    eff_enc = _detect_encoding_from_sample(sample_bytes) if req_enc == "auto" else req_enc
    sample_text = _decode_sample_text(sample_bytes, eff_enc, reached_eof)

    eff_quote = str(quote_char if quote_char is not None else '"')
    eff_quote = eff_quote[0] if eff_quote else ""
    eff_escape = str(escape_char or "")
    eff_escape = eff_escape[0] if eff_escape else ""
    eff_skip = max(0, int(skip_rows or 0))

    req_delim = normalize_delimiter_input(delimiter)
    eff_delim = _detect_delimiter(sample_text, eff_quote, eff_skip) if req_delim == "auto" else req_delim

    reader_kwargs: Dict[str, Any] = {"delimiter": eff_delim}
    if eff_quote:
        reader_kwargs["quotechar"] = eff_quote
        if eff_escape and eff_escape != eff_quote:
            reader_kwargs["escapechar"] = eff_escape
            reader_kwargs["doublequote"] = False
        else:
            reader_kwargs["doublequote"] = True
    else:
        reader_kwargs["quoting"] = csv.QUOTE_NONE
        if eff_escape:
            reader_kwargs["escapechar"] = eff_escape

    parsed_rows: List[List[str]] = []
    multiline_quoted = False
    reader = csv.reader(io.StringIO(sample_text), **reader_kwargs)
    for row_idx, row in enumerate(reader):
        if row_idx < eff_skip:
            continue
        if not row or (len(row) == 1 and row[0] == ""):
            continue
        if any(("\n" in cell or "\r" in cell) for cell in row):
            multiline_quoted = True
        parsed_rows.append(row)
        if len(parsed_rows) >= CSV_MAX_TYPE_SAMPLE_ROWS + 1:
            break

    if not parsed_rows:
        raise ValueError(f"未能从 CSV 样本中解析出任何有效数据行：{display_name}")

    eff_has_header = _infer_has_header(parsed_rows) if has_header is None else bool(has_header)
    if eff_has_header:
        raw_headers = list(parsed_rows[0])
        data_rows = parsed_rows[1:]
    else:
        col_n = max(len(r) for r in parsed_rows[:20])
        raw_headers = [f"col_{i + 1}" for i in range(col_n)]
        data_rows = parsed_rows

    col_count = max(len(raw_headers), max((len(r) for r in data_rows[:20]), default=0))
    headers: List[str] = []
    seen_names: Dict[str, int] = {}
    for i in range(col_count):
        base_name = str(raw_headers[i] if i < len(raw_headers) else "").lstrip("\ufeff").strip()
        if not base_name:
            base_name = f"col_{i + 1}"
        low = base_name.lower()
        if low in seen_names:
            seen_names[low] += 1
            base_name = f"{base_name}_{seen_names[low]}"
        else:
            seen_names[low] = 1
        headers.append(base_name)

    # 自动检测常见显式 NULL 标记（若用户未手动传 null_values）
    if null_values is None:
        detected_nulls: List[str] = []
        has_bs_n = False
        has_lit_null = False
        for r in data_rows[:200]:
            for cell in r:
                c_val = cell.strip() if trim_whitespace else cell
                if c_val == r"\N":
                    has_bs_n = True
                elif c_val == "NULL":
                    has_lit_null = True
        if has_bs_n:
            detected_nulls.append(r"\N")
        if has_lit_null:
            detected_nulls.append("NULL")
        eff_null_values = detected_nulls
    else:
        eff_null_values = _parse_null_values_opt(null_values)

    null_set = set(eff_null_values)
    columns_meta: List[Dict[str, Any]] = []
    for idx, cname in enumerate(headers):
        col_vals: List[str] = []
        sample_vals: List[str] = []
        has_null = False
        for r in data_rows[:CSV_MAX_TYPE_SAMPLE_ROWS]:
            raw_v = r[idx] if idx < len(r) else ""
            val = raw_v.strip() if trim_whitespace else raw_v
            if (empty_as_null and val == "") or (val in null_set):
                has_null = True
                continue
            col_vals.append(val)
            if len(sample_vals) < 4:
                sample_vals.append(val[:64])
        inferred_type, max_len = _infer_column_type(col_vals)
        columns_meta.append(
            {
                "index": idx,
                "column_name": cname,
                "data_type": inferred_type,
                "is_not_null": not has_null and bool(col_vals),
                "is_primary_key": False,
                "max_length": max_len,
                "sample_values": sample_vals,
                "column_comment": "",
            }
        )

    # 精确/高速估算总行数
    if reached_eof:
        estimated_rows = len(data_rows)
    else:
        sample_data_lines = max(1, len(data_rows))
        approx_header_bytes = len((sample_text.splitlines()[0] + "\n").encode("utf-8", errors="ignore")) if eff_has_header else 0
        avg_row_bytes = max(4.0, (len(sample_bytes) - approx_header_bytes) / sample_data_lines)
        uncomp_est_size = file_size * (3.5 if eff_comp in ("gzip", "zstd") else 1.0)
        estimated_rows = max(sample_data_lines, int(round(max(0.0, uncomp_est_size - approx_header_bytes) / avg_row_bytes)))

    preview_rows: List[List[str]] = []
    sample_rows: List[List[Optional[str]]] = []
    null_set_prev = set(eff_null_values)
    for r in data_rows[:CSV_MAX_PREVIEW_ROWS]:
        padded: List[str] = []
        norm_row: List[Optional[str]] = []
        for i in range(col_count):
            raw_cell = str(r[i] if i < len(r) else "")
            padded.append(raw_cell)
            cell_v = raw_cell.strip() if trim_whitespace else raw_cell
            if (empty_as_null and cell_v == "") or cell_v in null_set_prev:
                norm_row.append(None)
            else:
                norm_row.append(cell_v)
        preview_rows.append(padded)
        sample_rows.append(norm_row)

    return {
        "ok": True,
        "file_path": file_path if is_managed else abs_path,
        "display_name": display_name,
        "suggested_table_name": make_table_slug_from_filename(display_name),
        "is_managed_upload": is_managed,
        "file_size_bytes": file_size,
        "compression": eff_comp,
        "encoding": eff_enc,
        "delimiter": eff_delim,
        "delimiter_label": _DELIMITER_LABELS.get(eff_delim, repr(eff_delim)),
        "quote_char": eff_quote,
        "escape_char": eff_escape,
        "has_header": eff_has_header,
        "skip_rows": eff_skip,
        "null_values": eff_null_values,
        "empty_as_null": bool(empty_as_null),
        "trim_whitespace": bool(trim_whitespace),
        "multiline_quoted": multiline_quoted,
        "column_count": col_count,
        "estimated_rows": estimated_rows,
        "exact_row_count": reached_eof,
        "columns": columns_meta,
        "preview_rows": preview_rows,
        "sample_rows": sample_rows,
    }


def _norm_col_ident(name: str) -> str:
    s = clean_ident(name).lower()
    s = _IDENT_PREFIX_RE.sub("", s)
    return _NON_WORD_RE.sub("", s)


def _norm_comment(text: str) -> str:
    return _COMMENT_NOISE_RE.sub("", str(text or "").strip().lower())


def _bigram_dice(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if len(a) < 2 or len(b) < 2:
        return 1.0 if a == b else 0.0
    sa = {a[i : i + 2] for i in range(len(a) - 1)}
    sb = {b[i : i + 2] for i in range(len(b) - 1)}
    return (2.0 * len(sa & sb)) / max(1, len(sa) + len(sb))


def smart_match_csv_columns(
    csv_columns: Sequence[Dict[str, Any]],
    tgt_columns: Sequence[Dict[str, Any]],
    *,
    mode: str = "smart",
) -> List[Dict[str, Any]]:
    """CSV 列与目标表列智能配对（支持精确同名、中文表头↔英文列中文注释、归一化、模糊匹配及按列序映射）."""
    if str(mode or "smart").strip().lower() == "positional":
        out: List[Dict[str, Any]] = []
        for idx, sc in enumerate(csv_columns):
            cname = str(sc.get("column_name") or f"col_{idx + 1}")
            ctype = str(sc.get("data_type") or "VARCHAR(255)")
            if idx < len(tgt_columns):
                tc = tgt_columns[idx]
                out.append(
                    {
                        "source_column": cname,
                        "source_type": ctype,
                        "target_column": str(tc.get("column_name") or ""),
                        "target_type": str(tc.get("data_type") or ""),
                        "keep": True,
                        "mask_rule": "none",
                        "source_expr": "",
                        "match_reason": f"按列序第 {idx + 1} 列",
                        "match_confidence": 0.95,
                    }
                )
            else:
                out.append(
                    {
                        "source_column": cname,
                        "source_type": ctype,
                        "target_column": "",
                        "target_type": "",
                        "keep": False,
                        "mask_rule": "none",
                        "source_expr": "",
                        "match_reason": "超出目标列数",
                        "match_confidence": 0.0,
                    }
                )
        return out

    src_list = [
        {
            "name": str(c.get("column_name") or f"col_{i + 1}"),
            "lower": clean_ident(c.get("column_name") or "").lower(),
            "norm": _norm_col_ident(str(c.get("column_name") or "")),
            "comm": _norm_comment(str(c.get("column_name") or "")),
            "raw": c,
        }
        for i, c in enumerate(csv_columns)
    ]
    tgt_list = [
        {
            "name": clean_ident(c.get("column_name") or ""),
            "lower": clean_ident(c.get("column_name") or "").lower(),
            "norm": _norm_col_ident(str(c.get("column_name") or "")),
            "comm": _norm_comment(str(c.get("column_comment") or "")),
            "raw": c,
        }
        for c in tgt_columns
        if clean_ident(c.get("column_name") or "")
    ]

    matched_src: Dict[int, Tuple[int, str, float]] = {}
    used_tgt: set[int] = set()

    # Pass 1: 忽略大小写精确同名
    for si, sc in enumerate(src_list):
        for ti, tc in enumerate(tgt_list):
            if ti in used_tgt:
                continue
            if sc["lower"] and sc["lower"] == tc["lower"]:
                matched_src[si] = (ti, "精确同名", 1.0)
                used_tgt.add(ti)
                break

    # Pass 2: CSV 中文表头精确命中目标列中文注释（Excel/BI 导出 CSV 极高频！）
    for si, sc in enumerate(src_list):
        if si in matched_src or not sc["comm"]:
            continue
        for ti, tc in enumerate(tgt_list):
            if ti in used_tgt or not tc["comm"]:
                continue
            if sc["comm"] == tc["comm"]:
                matched_src[si] = (ti, "表头命中列注释", 0.96)
                used_tgt.add(ti)
                break

    # Pass 3: 归一化名称一致
    for si, sc in enumerate(src_list):
        if si in matched_src or not sc["norm"]:
            continue
        for ti, tc in enumerate(tgt_list):
            if ti in used_tgt or not tc["norm"]:
                continue
            if sc["norm"] == tc["norm"]:
                matched_src[si] = (ti, "名称归一化匹配", 0.90)
                used_tgt.add(ti)
                break

    # Pass 4: 注释相似度 + 名称模糊相似度（全局贪心降序）
    candidates: List[Tuple[float, int, int, str]] = []
    for si, sc in enumerate(src_list):
        if si in matched_src:
            continue
        for ti, tc in enumerate(tgt_list):
            if ti in used_tgt:
                continue
            best_score = 0.0
            best_reason = ""
            if sc["comm"] and tc["comm"]:
                dice = _bigram_dice(sc["comm"], tc["comm"])
                if dice >= 0.70:
                    best_score = 0.74 + (dice - 0.70) * 0.5
                    best_reason = f"表头与注释相似 ({int(round(dice * 100))}%)"
            if sc["norm"] and tc["norm"] and len(sc["norm"]) >= 3 and len(tc["norm"]) >= 3:
                ratio = difflib.SequenceMatcher(None, sc["norm"], tc["norm"]).ratio()
                if ratio >= 0.76 and ratio * 0.85 > best_score:
                    best_score = ratio * 0.85
                    best_reason = f"名称相似 ({int(round(ratio * 100))}%)"
            if best_score >= 0.68:
                candidates.append((best_score, si, ti, best_reason))

    candidates.sort(key=lambda x: x[0], reverse=True)
    for score, si, ti, reason in candidates:
        if si in matched_src or ti in used_tgt:
            continue
        matched_src[si] = (ti, reason, round(score, 2))
        used_tgt.add(ti)

    results: List[Dict[str, Any]] = []
    for si, sc in enumerate(src_list):
        hit = matched_src.get(si)
        if hit is not None:
            ti, reason, conf = hit
            tc = tgt_list[ti]
            results.append(
                {
                    "source_column": sc["name"],
                    "source_type": str(sc["raw"].get("data_type") or "VARCHAR(255)"),
                    "target_column": tc["name"],
                    "target_type": str(tc["raw"].get("data_type") or ""),
                    "keep": True,
                    "mask_rule": "none",
                    "source_expr": "",
                    "match_reason": reason,
                    "match_confidence": conf,
                }
            )
        else:
            results.append(
                {
                    "source_column": sc["name"],
                    "source_type": str(sc["raw"].get("data_type") or "VARCHAR(255)"),
                    "target_column": "",
                    "target_type": "",
                    "keep": False,
                    "mask_rule": "none",
                    "source_expr": "",
                    "match_reason": "未匹配",
                    "match_confidence": 0.0,
                }
            )
    return results


def render_csv_constant_value(expr: str, variables: Optional[Dict[str, Any]] = None) -> Tuple[Optional[str], bool]:
    """将派生/常量列表达式（如 `'${biz_date}'`、`'CORE'`、`0`、`NULL`）渲染为 `(value, is_null)`."""
    rendered = render_sql_variables(str(expr or "").strip(), variables or {}).strip()
    if not rendered or rendered.upper() == "NULL":
        return None, True
    if len(rendered) >= 2 and rendered[0] == "'" and rendered[-1] == "'":
        return rendered[1:-1].replace("''", "'"), False
    if len(rendered) >= 2 and rendered[0] == '"' and rendered[-1] == '"':
        return rendered[1:-1].replace('""', '"'), False
    return rendered, False


def build_csv_projections(
    csv_columns: Sequence[Dict[str, Any]],
    column_mappings: Sequence[Dict[str, Any]],
    derived_columns: Sequence[Dict[str, Any]],
    variables: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """根据 CSV 表头与列映射、派生常量列生成有序投影列表与对应目标列名列表."""
    idx_by_exact: Dict[str, int] = {}
    idx_by_lower: Dict[str, int] = {}
    for i, c in enumerate(csv_columns):
        nm = str(c.get("column_name") or "")
        ci = int(c.get("index", i))
        if nm:
            idx_by_exact.setdefault(nm, ci)
            idx_by_lower.setdefault(nm.lower(), ci)

    projections: List[Dict[str, Any]] = []
    target_cols: List[str] = []

    for m in column_mappings:
        if not m.get("keep", True):
            continue
        sc = str(m.get("source_column") or "").strip()
        tc = str(m.get("target_column") or sc).strip()
        if not sc or not tc:
            continue
        csv_idx = idx_by_exact.get(sc, idx_by_lower.get(sc.lower()))
        if csv_idx is None:
            continue
        projections.append(
            {
                "csv_index": csv_idx,
                "target_column": tc,
                "constant_value": None,
                "constant_is_null": False,
            }
        )
        target_cols.append(tc)

    for d in derived_columns:
        if not d.get("keep", True):
            continue
        tc = str(d.get("target_column") or "").strip()
        expr = str(d.get("expr") or "").strip()
        if not tc or not expr:
            continue
        val, is_null = render_csv_constant_value(expr, variables)
        projections.append(
            {
                "csv_index": None,
                "target_column": tc,
                "constant_value": val,
                "constant_is_null": is_null,
            }
        )
        target_cols.append(tc)

    return projections, target_cols


def explain_dws_zero_parse_csv(
    *,
    tgt_db_type: str,
    csv_info: Dict[str, Any],
    column_mappings: Sequence[Dict[str, Any]],
    projections: Sequence[Dict[str, Any]],
) -> Tuple[bool, List[str]]:
    """判定是否满足华为 DWS / PGSQL 零解析直通 COPY FROM STDIN 条件，并返回可读阻塞原因列表."""
    dt = normalize_dialect(tgt_db_type)
    blockers: List[str] = []
    if dt not in ("DWS", "PGSQL", "KINGBASE"):
        blockers.append(f"目标库方言为 {dt}（非 DWS/PGSQL 协议族）")
        return False, blockers
    if has_active_masking(column_mappings):
        blockers.append("已开启敏感列在线脱敏（需逐行改写）")
    enc = normalize_encoding_input(csv_info.get("encoding", "utf-8"))
    if enc not in ("utf-8", "utf-8-sig"):
        blockers.append(f"文件编码为 {enc.upper()}（需流式转码为 UTF-8）")
    if bool(csv_info.get("trim_whitespace", False)):
        blockers.append("已启用去除单元格首尾空白")
    delim = str(csv_info.get("delimiter") or ",")
    quote = str(csv_info.get("quote_char") if csv_info.get("quote_char") is not None else '"')
    esc = str(csv_info.get("escape_char") or "")
    if len(delim) != 1 or ord(delim) >= 128 or delim in ("\r", "\n", "'", "\\"):
        blockers.append("自定义分隔符不兼容原生 COPY CSV")
    if len(quote) != 1 or ord(quote) >= 128 or quote == delim or quote in ("\r", "\n", "'", "\\"):
        blockers.append("引号设置不兼容原生 COPY CSV")
    if esc and esc != quote:
        blockers.append("自定义转义符与引号不一致")
    src_col_cnt = int(csv_info.get("column_count") or len(csv_info.get("columns") or []))
    if src_col_cnt <= 0 or len(projections) != src_col_cnt:
        blockers.append("目标列已裁剪或新增派生常量列（列数与原文件不同）")
    else:
        for i, proj in enumerate(projections):
            if proj.get("csv_index") != i or proj.get("constant_value") is not None or proj.get("constant_is_null"):
                blockers.append("列顺序已重排或包含派生常量列")
                break
    empty_as_null = bool(csv_info.get("empty_as_null", True))
    null_vals = [str(x) for x in (csv_info.get("null_values") or []) if str(x) != ""]
    if empty_as_null:
        if len(null_vals) > 0:
            blockers.append("同时启用了空串转 NULL 与自定义 NULL 标记")
    else:
        if not (len(null_vals) == 1 and len(null_vals[0]) <= 16 and "'" not in null_vals[0] and "\n" not in null_vals[0]):
            blockers.append("自定义 NULL 标记数量或格式不兼容单参数 COPY NULL")
    return (len(blockers) == 0), blockers


def can_use_dws_zero_parse_csv(
    *,
    tgt_db_type: str,
    csv_info: Dict[str, Any],
    column_mappings: Sequence[Dict[str, Any]],
    projections: Sequence[Dict[str, Any]],
) -> bool:
    """判定是否满足华为 DWS / PGSQL 零解析原始字节直通 COPY FROM STDIN 条件."""
    ok, _ = explain_dws_zero_parse_csv(
        tgt_db_type=tgt_db_type,
        csv_info=csv_info,
        column_mappings=column_mappings,
        projections=projections,
    )
    return ok


def preview_csv_mapped_rows(
    store: Any,
    *,
    file_path: str,
    csv_options: Optional[Dict[str, Any]] = None,
    column_mappings: Sequence[Dict[str, Any]] = (),
    derived_columns: Sequence[Dict[str, Any]] = (),
    variables: Optional[Dict[str, Any]] = None,
    mask_salt: str = "dataog-migrator",
    limit: int = 10,
) -> Dict[str, Any]:
    """按当前列映射、派生常量与在线脱敏规则实时预演前 N 行将要落库的数据（毫秒级局部读取）."""
    opts = dict(csv_options or {})
    csv_info = inspect_csv_file(
        store,
        file_path,
        encoding=str(opts.get("encoding") or "auto"),
        delimiter=str(opts.get("delimiter") or "auto"),
        quote_char=str(opts.get("quote_char") if opts.get("quote_char") is not None else '"'),
        escape_char=str(opts.get("escape_char") or ""),
        has_header=opts.get("has_header"),
        skip_rows=int(opts.get("skip_rows") or 0),
        null_values=opts.get("null_values"),
        empty_as_null=bool(opts.get("empty_as_null", True)),
        trim_whitespace=bool(opts.get("trim_whitespace", False)),
        compression=str(opts.get("compression") or "auto"),
    )
    csv_cols = list(csv_info.get("columns") or [])
    eff_maps = list(column_mappings or [])
    if not eff_maps:
        eff_maps = [
            {
                "source_column": c.get("column_name", ""),
                "source_type": c.get("data_type", "VARCHAR(255)"),
                "target_column": c.get("column_name", ""),
                "target_type": c.get("data_type", "VARCHAR(255)"),
                "keep": True,
                "mask_rule": "none",
            }
            for c in csv_cols
        ]

    warnings: List[str] = []
    try:
        projections, target_cols = build_csv_projections(csv_cols, eff_maps, derived_columns or [], variables or {})
    except Exception as exc:
        warnings.append(str(exc))
        projections, target_cols = build_csv_projections(csv_cols, eff_maps, [], {})

    idx_by_exact = {str(c.get("column_name") or ""): int(c.get("index", i)) for i, c in enumerate(csv_cols) if c.get("column_name")}
    idx_by_lower = {str(c.get("column_name") or "").lower(): int(c.get("index", i)) for i, c in enumerate(csv_cols) if c.get("column_name")}
    kept_maps = [
        m
        for m in eff_maps
        if m.get("keep", True)
        and str(m.get("source_column") or "").strip()
        and str(m.get("target_column") or m.get("source_column") or "").strip()
        and idx_by_exact.get(
            str(m.get("source_column") or "").strip(),
            idx_by_lower.get(str(m.get("source_column") or "").strip().lower()),
        )
        is not None
    ]
    row_tf = compile_row_transformer(kept_maps, salt=mask_salt, always_clean_nul=True)

    abs_path, _, _ = resolve_csv_file_path(store, file_path)
    cap = max(1, min(50, int(limit or 10)))
    cancel_tok = CancelToken()
    csv_spec = {
        "encoding": csv_info["encoding"],
        "delimiter": csv_info["delimiter"],
        "quote_char": csv_info["quote_char"],
        "escape_char": csv_info["escape_char"],
        "has_header": csv_info["has_header"],
        "skip_rows": csv_info["skip_rows"],
        "null_values": csv_info["null_values"],
        "empty_as_null": csv_info["empty_as_null"],
        "trim_whitespace": csv_info["trim_whitespace"],
        "compression": csv_info["compression"],
    }
    mapped_rows: List[List[Any]] = []
    for r in _iter_csv_projected_rows(abs_path, csv_spec, projections, cancel_tok):
        out_r = row_tf(r) if row_tf is not None else r
        mapped_rows.append(list(out_r))
        if len(mapped_rows) >= cap:
            break

    col_descriptors: List[Dict[str, Any]] = []
    for m in kept_maps:
        rule = str(m.get("mask_rule") or "none").strip().lower()
        col_descriptors.append(
            {
                "name": str(m.get("target_column") or m.get("source_column") or ""),
                "source_column": str(m.get("source_column") or ""),
                "data_type": str(m.get("target_type") or m.get("source_type") or "TEXT"),
                "masked": rule not in ("", "none"),
                "mask_rule": rule or "none",
                "derived": False,
                "is_partition_key": False,
                "is_not_null": bool(m.get("is_not_null", False)),
                "is_primary_key": bool(m.get("is_primary_key", False)),
            }
        )
    for d in derived_columns or []:
        if not d.get("keep", True):
            continue
        tc = str(d.get("target_column") or "").strip()
        expr = str(d.get("expr") or "").strip()
        if tc and expr:
            col_descriptors.append(
                {
                    "name": tc,
                    "source_column": "",
                    "data_type": str(d.get("target_type") or "VARCHAR(64)"),
                    "masked": False,
                    "mask_rule": "none",
                    "derived": True,
                    "is_partition_key": False,
                    "is_not_null": False,
                    "is_primary_key": False,
                }
            )

    return {
        "csv_info": csv_info,
        "projections": projections,
        "target_cols": target_cols,
        "columns": col_descriptors,
        "rows": mapped_rows,
        "raw_columns": [str(c.get("column_name") or "") for c in csv_cols],
        "raw_rows": list(csv_info.get("preview_rows") or [])[:cap],
        "row_count": len(mapped_rows),
        "warnings": warnings,
    }


def _open_csv_text_stream(abs_path: str, compression: str, encoding: str) -> Any:
    enc = normalize_encoding_input(encoding)
    if enc == "auto":
        enc = "utf-8-sig"
    py_enc = {
        "utf-8-sig": "utf-8-sig",
        "utf-8": "utf-8",
        "gb18030": "gb18030",
        "utf-16le": "utf-16-le",
        "utf-16be": "utf-16-be",
        "latin1": "latin-1",
    }.get(enc, "utf-8")
    if compression == "gzip":
        return gzip.open(abs_path, "rt", encoding=py_enc, errors="replace", newline="")
    if compression == "zstd":
        try:
            import zstandard  # type: ignore

            raw_fh = open(abs_path, "rb")
            dctx = zstandard.ZstdDecompressor()
            stream = dctx.stream_reader(raw_fh)
            tw = io.TextIOWrapper(stream, encoding=py_enc, errors="replace", newline="")
            tw._dm_raw_fh = raw_fh  # type: ignore[attr-defined]
            return tw
        except ImportError as exc:
            raise RuntimeError("内置 Python 通道读取 .zst 压缩 CSV 需要安装 zstandard 或启用 Rust Sidecar 极速引擎") from exc
    return open(abs_path, "r", encoding=py_enc, errors="replace", newline="")


def _iter_csv_projected_rows(
    abs_path: str,
    csv_spec: Dict[str, Any],
    projections: Sequence[Dict[str, Any]],
    cancel_token: CancelToken,
) -> Iterator[List[Any]]:
    comp = detect_compression(abs_path, str(csv_spec.get("compression") or "auto"))
    enc = str(csv_spec.get("encoding") or "utf-8")
    delim = str(csv_spec.get("delimiter") or ",")
    quote = str(csv_spec.get("quote_char") if csv_spec.get("quote_char") is not None else '"')
    esc = str(csv_spec.get("escape_char") or "")
    has_header = bool(csv_spec.get("has_header", True))
    skip_rows = max(0, int(csv_spec.get("skip_rows") or 0))
    empty_as_null = bool(csv_spec.get("empty_as_null", True))
    trim_ws = bool(csv_spec.get("trim_whitespace", False))
    null_set = {str(x) for x in (csv_spec.get("null_values") or []) if str(x) != ""}

    reader_kwargs: Dict[str, Any] = {"delimiter": delim[0] if delim else ","}
    if quote:
        reader_kwargs["quotechar"] = quote[0]
        if esc and esc[0] != quote[0]:
            reader_kwargs["escapechar"] = esc[0]
            reader_kwargs["doublequote"] = False
        else:
            reader_kwargs["doublequote"] = True
    else:
        reader_kwargs["quoting"] = csv.QUOTE_NONE
        if esc:
            reader_kwargs["escapechar"] = esc[0]

    proj_plan = [
        (p.get("csv_index"), p.get("constant_value"), bool(p.get("constant_is_null")))
        for p in projections
    ]

    fh = _open_csv_text_stream(abs_path, comp, enc)
    try:
        reader = csv.reader(fh, **reader_kwargs)
        skipped = 0
        header_skipped = not has_header
        for raw_row in reader:
            if cancel_token.abort_requested:
                raise JobAbortedError("任务已强行中止")
            if skipped < skip_rows:
                skipped += 1
                continue
            if not header_skipped:
                header_skipped = True
                continue
            if not raw_row or (len(raw_row) == 1 and raw_row[0] == ""):
                continue
            rlen = len(raw_row)
            out_row: List[Any] = []
            for csv_idx, const_val, const_null in proj_plan:
                if csv_idx is None:
                    out_row.append(None if const_null else const_val)
                elif csv_idx < rlen:
                    cell = raw_row[csv_idx]
                    if "\x00" in cell:
                        cell = cell.replace("\x00", "")
                    if trim_ws:
                        cell = cell.strip()
                    if (empty_as_null and cell == "") or (cell in null_set):
                        out_row.append(None)
                    else:
                        out_row.append(cell)
                else:
                    out_row.append(None)
            yield out_row
    finally:
        raw_ref = getattr(fh, "_dm_raw_fh", None)
        try:
            fh.close()
        finally:
            if raw_ref is not None:
                try:
                    raw_ref.close()
                except Exception:
                    pass


def _stream_csv_to_pg_dws_copy_parallel(
    ctx: Any,
    *,
    abs_path: str,
    csv_spec: Dict[str, Any],
    projections: Sequence[Dict[str, Any]],
    tgt_conn_id: str,
    tgt_dialect: str,
    tgt_schema: str,
    write_table: str,
    target_cols: Sequence[str],
    row_transformer: Optional[Callable[[Sequence[Any]], List[Any]]],
    perf_cfg: Dict[str, Any],
    cancel_token: CancelToken,
    on_progress: Optional[Callable[[int, int, int], None]] = None,
    on_read_progress: Optional[Callable[[int, int, int], None]] = None,
) -> Tuple[int, int, str]:
    """内置纯 Python 通道也对华为 DWS / PGSQL 启用多连接并发 COPY FROM STDIN (64-128MB 提交窗口)."""
    fq = qualify_table(tgt_schema, write_table, tgt_dialect)
    cols_sql = ", ".join(quote_ident(c, tgt_dialect) for c in target_cols)
    copy_in_sql = f"COPY {fq} ({cols_sql}) FROM STDIN WITH (FORMAT csv, NULL '\\N')"
    copy_in_legacy_sql = f"COPY {fq} ({cols_sql}) FROM STDIN CSV NULL '\\N'"
    use_legacy_copy_in = [False]

    fanout_writers = max(1, min(16, int(perf_cfg.get("writer_concurrency") or 8)))
    chunk_bytes = max(512 * 1024, int(perf_cfg.get("chunk_bytes_mb") or 8) * 1024 * 1024)
    commit_bytes = max(8 * 1024 * 1024, int(perf_cfg.get("commit_bytes_mb") or 64) * 1024 * 1024)
    mem_budget_bytes = max(64 * 1024 * 1024, int(perf_cfg.get("memory_budget_mb") or 512) * 1024 * 1024)
    max_q = max(4, mem_budget_bytes // max(512 * 1024, chunk_bytes))

    chunk_q: "queue.Queue[Optional[Tuple[bytes, int]]]" = queue.Queue(maxsize=max_q)
    stats_lock = threading.Lock()
    in_flight = [0]
    written_rows = [0]
    written_bytes = [0]
    writer_err: List[BaseException] = []
    read_failed_evt = threading.Event()

    def _writer_worker() -> None:
        next_item: Optional[Tuple[bytes, int]] = None
        item_owned = False
        try:
            while True:
                if cancel_token.abort_requested or writer_err or read_failed_evt.is_set():
                    return
                try:
                    next_item = chunk_q.get(timeout=0.2)
                    break
                except queue.Empty:
                    continue
            if next_item is None:
                chunk_q.task_done()
                return
            item_owned = True
            with open_writable_conn(ctx, tgt_conn_id, timeout_sec=300) as wconn:
                whkey = cancel_token.register_handle(wconn, tgt_dialect)
                try:
                    cur = wconn.cursor()
                    try:
                        _ensure_standard_conforming_strings(wconn, cur)

                        def _on_chunk_done(r_cnt: int, rem_b: int, total_b: int) -> None:
                            with stats_lock:
                                in_flight[0] = max(0, in_flight[0] - total_b)
                                cur_mem = in_flight[0]
                            if on_progress:
                                on_progress(r_cnt, rem_b, cur_mem)

                        def _on_frame_bytes(frame_b: int) -> None:
                            if on_progress and frame_b > 0:
                                with stats_lock:
                                    cur_mem = in_flight[0]
                                on_progress(0, frame_b, cur_mem)

                        def _on_abandon_chunk(total_b: int) -> None:
                            with stats_lock:
                                in_flight[0] = max(0, in_flight[0] - total_b)

                        while True:
                            if cancel_token.abort_requested:
                                raise JobAbortedError("任务已强行中止")
                            if writer_err or read_failed_evt.is_set():
                                return
                            assert next_item is not None
                            reader = _StreamingCopyCommitReader(
                                first_item=next_item,
                                chunk_q=chunk_q,
                                commit_bytes=commit_bytes,
                                cancel_token=cancel_token,
                                writer_err=writer_err,
                                on_chunk_done=_on_chunk_done,
                                on_frame_bytes=_on_frame_bytes,
                                on_abandon_chunk=_on_abandon_chunk,
                                read_failed=read_failed_evt,
                            )
                            item_owned = False
                            try:
                                eff_sql = copy_in_legacy_sql if use_legacy_copy_in[0] else copy_in_sql
                                try:
                                    _copy_expert_buffered(cur, eff_sql, reader)
                                except Exception as copy_exc:
                                    if reader.aborted:
                                        wconn.rollback()
                                        if cancel_token.abort_requested:
                                            raise JobAbortedError("任务已强行中止") from copy_exc
                                        return
                                    if (
                                        not use_legacy_copy_in[0]
                                        and reader.session_bytes == 0
                                        and _is_copy_syntax_error(copy_exc)
                                    ):
                                        wconn.rollback()
                                        _ensure_standard_conforming_strings(wconn, cur)
                                        use_legacy_copy_in[0] = True
                                        _copy_expert_buffered(cur, copy_in_legacy_sql, reader)
                                    else:
                                        raise
                                if reader.aborted or cancel_token.abort_requested or writer_err or read_failed_evt.is_set():
                                    wconn.rollback()
                                    if cancel_token.abort_requested:
                                        raise JobAbortedError("任务已强行中止")
                                    return
                                wconn.commit()
                                with stats_lock:
                                    written_rows[0] += reader.session_rows
                                    written_bytes[0] += reader.session_bytes
                            finally:
                                reader.release_unfinished()

                            if reader.eof:
                                return
                            while True:
                                if cancel_token.abort_requested:
                                    raise JobAbortedError("任务已强行中止")
                                if writer_err or read_failed_evt.is_set():
                                    return
                                try:
                                    nxt = chunk_q.get(timeout=0.2)
                                    break
                                except queue.Empty:
                                    continue
                            if nxt is None:
                                chunk_q.task_done()
                                return
                            next_item = nxt
                            item_owned = True
                    except BaseException:
                        try:
                            wconn.rollback()
                        except Exception:
                            pass
                        raise
                    finally:
                        cur.close()
                finally:
                    cancel_token.unregister_handle(whkey)
        except BaseException as exc:
            writer_err.append(exc)
        finally:
            if item_owned and next_item is not None:
                with stats_lock:
                    in_flight[0] = max(0, in_flight[0] - len(next_item[0]))
                chunk_q.task_done()

    w_threads = [threading.Thread(target=_writer_worker, daemon=True) for _ in range(fanout_writers)]
    for wt in w_threads:
        wt.start()

    read_exc: Optional[BaseException] = None
    try:
        buf_lines: List[str] = []
        buf_bytes = 0
        buf_rows = 0
        warmup_bytes = max(256 * 1024, min(1024 * 1024, chunk_bytes // 8))
        warmup_rem = min(16, fanout_writers * 2) if fanout_writers > 1 else 1

        def _flush_buf() -> None:
            nonlocal buf_lines, buf_bytes, buf_rows, warmup_rem
            if not buf_lines:
                return
            payload = "".join(buf_lines).encode("utf-8")
            rows_n = buf_rows
            buf_lines = []
            buf_bytes = 0
            buf_rows = 0
            if warmup_rem > 0:
                warmup_rem -= 1
            while in_flight[0] > mem_budget_bytes and not cancel_token.abort_requested and not writer_err:
                time.sleep(0.015)
            if cancel_token.abort_requested:
                raise JobAbortedError("任务已强行中止")
            if writer_err:
                raise writer_err[0]
            with stats_lock:
                in_flight[0] += len(payload)
                cur_mem = in_flight[0]
            if on_read_progress:
                on_read_progress(rows_n, len(payload), cur_mem)
            while True:
                if writer_err:
                    with stats_lock:
                        in_flight[0] = max(0, in_flight[0] - len(payload))
                    raise writer_err[0]
                if cancel_token.abort_requested:
                    with stats_lock:
                        in_flight[0] = max(0, in_flight[0] - len(payload))
                    raise JobAbortedError("任务已强行中止")
                try:
                    chunk_q.put((payload, rows_n), timeout=0.2)
                    break
                except queue.Full:
                    continue

        for row in _iter_csv_projected_rows(abs_path, csv_spec, projections, cancel_token):
            if writer_err:
                raise writer_err[0]
            out_r = row_transformer(row) if row_transformer is not None else row
            line = ",".join(_format_pg_csv_cell(v) for v in out_r) + "\n"
            buf_lines.append(line)
            buf_bytes += len(line)
            buf_rows += 1
            cur_thresh = warmup_bytes if warmup_rem > 0 else chunk_bytes
            if buf_bytes >= cur_thresh:
                _flush_buf()
        _flush_buf()
    except BaseException as exc:
        read_exc = exc
        read_failed_evt.set()
    finally:
        aborted_or_err = bool(writer_err or read_exc is not None or cancel_token.abort_requested)
        if aborted_or_err:
            while True:
                try:
                    dropped = chunk_q.get_nowait()
                    if dropped is not None:
                        with stats_lock:
                            in_flight[0] = max(0, in_flight[0] - len(dropped[0]))
                    chunk_q.task_done()
                except queue.Empty:
                    break
            for _ in range(len(w_threads)):
                try:
                    chunk_q.put_nowait(None)
                except queue.Full:
                    break
        else:
            sentinels = 0
            while sentinels < len(w_threads) and any(wt.is_alive() for wt in w_threads):
                if writer_err or cancel_token.abort_requested:
                    break
                try:
                    chunk_q.put(None, timeout=0.2)
                    sentinels += 1
                except queue.Full:
                    continue
        for wt in w_threads:
            wt.join(timeout=30.0 if not aborted_or_err else 10.0)

    final_err = (writer_err[0] if writer_err else None) or read_exc
    if final_err is not None:
        raise final_err
    return written_rows[0], written_bytes[0], (copy_in_legacy_sql if use_legacy_copy_in[0] else copy_in_sql)


def run_builtin_csv_import_table(
    ctx: Any,
    *,
    abs_path: str,
    csv_spec: Dict[str, Any],
    projections: Sequence[Dict[str, Any]],
    tgt_conn_id: str,
    tgt_adapter: BaseProtocolAdapter,
    tgt_schema: str,
    tgt_table: str,
    target_cols: Sequence[str],
    create_ddl: str,
    write_mode: str,
    delete_where_sql: str,
    key_cols: Sequence[str],
    perf_cfg: Dict[str, Any],
    row_transformer: Optional[Callable[[Sequence[Any]], List[Any]]],
    cancel_token: CancelToken,
    is_resume: bool = False,
    auto_create: bool = True,
    upsert_conflict_mode: str = "update",
    has_physical_unique_key: Optional[bool] = None,
    truncate_method: str = "truncate",
    allow_empty_delete: bool = False,
    target_partition_keys: Sequence[str] = (),
    target_table_columns: Sequence[Dict[str, Any]] = (),
    on_progress: Optional[Callable[[int, int, int], None]] = None,
    on_read_progress: Optional[Callable[[int, int, int], None]] = None,
    secrets: Sequence[str] = (),
) -> Dict[str, Any]:
    """内置纯 Python 高速 CSV 导入主执行器（DWS/PG 并发 COPY FROM STDIN，Inceptor 多线程超向量批写，其余多线程批量写）."""
    tgt_prof = ctx.connection_hub.require_profile(tgt_conn_id)
    tgt_dialect = normalize_dialect(getattr(tgt_prof, "db_type", tgt_adapter.dialect_name))
    mode = str(write_mode or "append").strip().lower()
    use_staging = mode == "upsert"
    staging_table = f"_dog_stg_{uuid.uuid4().hex[:8]}" if use_staging else ""
    write_table = staging_table or tgt_table
    sql_proofs: List[str] = []
    errors: List[str] = []
    error_details: List[Dict[str, Any]] = []
    t_rows = 0
    t_bytes = 0

    try:
        with open_writable_conn(ctx, tgt_conn_id, timeout_sec=120) as tconn:
            if tgt_dialect == "INCEPTOR":
                sql_proofs.extend(
                    tgt_adapter.prepare_target_table(
                        tconn,
                        schema_name=tgt_schema,
                        table_name=tgt_table,
                        create_ddl=create_ddl,
                        write_mode="append" if use_staging else mode,
                        delete_where_sql=delete_where_sql,
                        auto_create=auto_create,
                        is_resume=is_resume,
                        target_partition_keys=target_partition_keys,
                        truncate_method=truncate_method,
                        allow_empty_delete=allow_empty_delete,
                    )
                )
            else:
                sql_proofs.extend(
                    tgt_adapter.prepare_target_table(
                        tconn,
                        schema_name=tgt_schema,
                        table_name=tgt_table,
                        create_ddl=create_ddl,
                        write_mode="append" if use_staging else mode,
                        delete_where_sql=delete_where_sql,
                        auto_create=auto_create,
                        is_resume=is_resume,
                        truncate_method=truncate_method,
                        allow_empty_delete=allow_empty_delete,
                    )
                )
            if use_staging:
                fq_tgt = qualify_table(tgt_schema, tgt_table, tgt_dialect)
                fq_stg = qualify_table(tgt_schema, staging_table, tgt_dialect)
                stg_ddl = create_ddl.replace(fq_tgt, fq_stg, 1) if (create_ddl and fq_tgt in create_ddl) else ""
                if not stg_ddl:
                    col_t = "STRING" if tgt_dialect == "INCEPTOR" else "TEXT"
                    cols_ddl = ", ".join(f"{quote_ident(c, tgt_dialect)} {col_t}" for c in target_cols)
                    stg_ddl = f"CREATE TABLE {fq_stg} ({cols_ddl})"
                tgt_adapter.drop_table_if_exists(tconn, tgt_schema, staging_table)
                sql_proofs.extend(
                    tgt_adapter.prepare_target_table(
                        tconn,
                        schema_name=tgt_schema,
                        table_name=staging_table,
                        create_ddl=stg_ddl,
                        write_mode="append",
                        auto_create=True,
                        is_resume=False,
                    )
                )
    except Exception as prep_exc:
        ed = extract_exception_diagnostics(
            prep_exc,
            stage="prepare",
            sql=str(getattr(prep_exc, "_dm_failed_sql", "") or create_ddl),
            secrets=secrets,
        )
        return {
            "rows_done": 0,
            "bytes_done": 0,
            "sql_proofs": sql_proofs,
            "errors": [f"[目标建表/清理] {ed['message']}"],
            "error_details": [ed],
        }

    # 判定是否可用 psycopg2 copy_expert 并发直灌
    use_pg_copy = False
    if tgt_dialect in ("DWS", "PGSQL", "KINGBASE"):
        try:
            with open_writable_conn(ctx, tgt_conn_id, timeout_sec=30) as probe_c:
                cur = probe_c.cursor()
                use_pg_copy = hasattr(cur, "copy_expert")
                cur.close()
        except Exception:
            use_pg_copy = False

    try:
        if use_pg_copy:
            t_rows, t_bytes, copy_sql = _stream_csv_to_pg_dws_copy_parallel(
                ctx,
                abs_path=abs_path,
                csv_spec=csv_spec,
                projections=projections,
                tgt_conn_id=tgt_conn_id,
                tgt_dialect=tgt_dialect,
                tgt_schema=tgt_schema,
                write_table=write_table,
                target_cols=target_cols,
                row_transformer=row_transformer,
                perf_cfg=perf_cfg,
                cancel_token=cancel_token,
                on_progress=on_progress,
                on_read_progress=on_read_progress,
            )
            sql_proofs.append(copy_sql)
        else:
            # 通用多连接并发批写通道（Inceptor 共享 InceptorTableWriteState + VECTOR_EXPLODE 大批次）
            eff_writers = 1 if tgt_dialect == "SQLITE" else max(1, min(12, int(perf_cfg.get("writer_concurrency") or 6)))
            batch_size = max(1000, min(30000, int(perf_cfg.get("batch_size") or 20000)))
            if tgt_dialect == "INCEPTOR":
                batch_size = max(10000, min(30000, batch_size))
            batch_q: "queue.Queue[Optional[Tuple[List[List[Any]], int]]]" = queue.Queue(maxsize=max(4, eff_writers * 2))
            stats_lock = threading.Lock()
            in_flight = [0]
            written_rows = [0]
            written_bytes = [0]
            writer_err: List[BaseException] = []
            inc_state: Any = None
            if tgt_dialect == "INCEPTOR":
                from .engines.inceptor import InceptorTableWriteState

                inc_state = InceptorTableWriteState()

            def _batch_writer() -> None:
                first_item: Optional[Tuple[List[List[Any]], int]] = None
                try:
                    while True:
                        if cancel_token.abort_requested or writer_err:
                            return
                        try:
                            first_item = batch_q.get(timeout=0.2)
                            break
                        except queue.Empty:
                            continue
                    if first_item is None:
                        batch_q.task_done()
                        return
                    with open_writable_conn(ctx, tgt_conn_id, timeout_sec=300) as wconn:
                        hkey = cancel_token.register_handle(wconn, tgt_dialect)
                        try:
                            cur_item: Optional[Tuple[List[List[Any]], int]] = first_item
                            while cur_item is not None:
                                rows_b, est_b = cur_item
                                try:
                                    if cancel_token.abort_requested:
                                        raise JobAbortedError("任务已强行中止")
                                    if writer_err:
                                        return
                                    if tgt_dialect == "INCEPTOR":
                                        w_cnt = tgt_adapter.write_batch(
                                            wconn,
                                            tgt_schema,
                                            write_table,
                                            target_cols,
                                            rows_b,
                                            profile=tgt_prof,
                                            target_partition_keys=() if use_staging else target_partition_keys,
                                            target_table_columns=() if use_staging else target_table_columns,
                                            table_state=inc_state,
                                            cancel_token=cancel_token,
                                        )
                                    else:
                                        w_cnt = tgt_adapter.write_batch(
                                            wconn,
                                            tgt_schema,
                                            write_table,
                                            target_cols,
                                            rows_b,
                                            profile=tgt_prof,
                                        )
                                    with stats_lock:
                                        written_rows[0] += int(w_cnt)
                                        written_bytes[0] += est_b
                                        in_flight[0] = max(0, in_flight[0] - est_b)
                                        cur_mem = in_flight[0]
                                    if on_progress:
                                        on_progress(int(w_cnt), est_b, cur_mem)
                                finally:
                                    batch_q.task_done()
                                cur_item = None
                                while True:
                                    if cancel_token.abort_requested or writer_err:
                                        return
                                    try:
                                        nxt = batch_q.get(timeout=0.2)
                                        break
                                    except queue.Empty:
                                        continue
                                if nxt is None:
                                    batch_q.task_done()
                                    return
                                cur_item = nxt
                        finally:
                            cancel_token.unregister_handle(hkey)
                except BaseException as exc:
                    writer_err.append(exc)

            w_threads = [threading.Thread(target=_batch_writer, daemon=True) for _ in range(eff_writers)]
            for wt in w_threads:
                wt.start()

            read_exc: Optional[BaseException] = None
            try:
                buf: List[List[Any]] = []
                buf_est_b = 0
                for row in _iter_csv_projected_rows(abs_path, csv_spec, projections, cancel_token):
                    if writer_err:
                        raise writer_err[0]
                    out_r = row_transformer(row) if row_transformer is not None else row
                    buf.append(out_r)
                    buf_est_b += sum((len(str(v)) + 2) if v is not None else 2 for v in out_r) + 4
                    if len(buf) >= batch_size:
                        with stats_lock:
                            in_flight[0] += buf_est_b
                            cur_mem = in_flight[0]
                        if on_read_progress:
                            on_read_progress(len(buf), buf_est_b, cur_mem)
                        while True:
                            if writer_err:
                                raise writer_err[0]
                            if cancel_token.abort_requested:
                                raise JobAbortedError("任务已强行中止")
                            try:
                                batch_q.put((buf, buf_est_b), timeout=0.2)
                                break
                            except queue.Full:
                                continue
                        buf = []
                        buf_est_b = 0
                if buf:
                    with stats_lock:
                        in_flight[0] += buf_est_b
                        cur_mem = in_flight[0]
                    if on_read_progress:
                        on_read_progress(len(buf), buf_est_b, cur_mem)
                    while True:
                        if writer_err:
                            raise writer_err[0]
                        if cancel_token.abort_requested:
                            raise JobAbortedError("任务已强行中止")
                        try:
                            batch_q.put((buf, buf_est_b), timeout=0.2)
                            break
                        except queue.Full:
                            continue
            except BaseException as exc:
                read_exc = exc
            finally:
                for _ in range(len(w_threads)):
                    while any(wt.is_alive() for wt in w_threads):
                        try:
                            batch_q.put(None, timeout=0.2)
                            break
                        except queue.Full:
                            if writer_err or cancel_token.abort_requested:
                                break
                            continue
                for wt in w_threads:
                    wt.join(timeout=30.0)
            if writer_err:
                raise writer_err[0]
            if read_exc is not None:
                raise read_exc
            t_rows = written_rows[0]
            t_bytes = written_bytes[0]
    except Exception as exc:
        ed = extract_exception_diagnostics(
            exc,
            stage=str(getattr(exc, "_dm_stage", "") or "write"),
            sql=str(getattr(exc, "_dm_failed_sql", "") or ""),
            rows_done=t_rows,
            secrets=secrets,
        )
        errors.append(ed["message"])
        error_details.append(ed)

    if use_staging:
        try:
            with open_writable_conn(ctx, tgt_conn_id, timeout_sec=180) as mconn:
                if not errors and not cancel_token.abort_requested:
                    if tgt_dialect == "INCEPTOR":
                        merge_sql = tgt_adapter.merge_staging_to_target(
                            mconn,
                            schema_name=tgt_schema,
                            staging_table=staging_table,
                            target_table=tgt_table,
                            target_cols=target_cols,
                            key_cols=key_cols,
                            target_partition_keys=target_partition_keys,
                            conflict_mode=upsert_conflict_mode,
                            has_physical_unique_key=has_physical_unique_key,
                        )
                    else:
                        merge_sql = tgt_adapter.merge_staging_to_target(
                            mconn,
                            schema_name=tgt_schema,
                            staging_table=staging_table,
                            target_table=tgt_table,
                            target_cols=target_cols,
                            key_cols=key_cols,
                            conflict_mode=upsert_conflict_mode,
                            has_physical_unique_key=has_physical_unique_key,
                        )
                    sql_proofs.append(merge_sql)
                tgt_adapter.drop_table_if_exists(mconn, tgt_schema, staging_table)
        except Exception as m_exc:
            ed = extract_exception_diagnostics(
                m_exc,
                stage="merge",
                sql=str(getattr(m_exc, "_dm_failed_sql", "") or ""),
                rows_done=t_rows,
                secrets=secrets,
            )
            errors.append(sanitize_diagnostic_text(ed["message"], secrets=secrets))
            error_details.append(ed)

    return {
        "rows_done": t_rows,
        "bytes_done": t_bytes,
        "sql_proofs": sql_proofs,
        "errors": errors,
        "error_details": error_details,
    }
