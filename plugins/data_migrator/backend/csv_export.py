"""高速跨库 CSV 导出引擎：只读 SQL 安全护栏、OS 原生保存/定位、DWS 零解析 COPY TO STDOUT、多核转码/脱敏/分卷/Gzip 与安全托管下载 (csv_export.py).

核心设计原则：
1. 严格只读：导出源库绝不触发目标写锁；自定义 SQL 强制经由 ReadOnlySqlGuard（平台底座 + 离线词法双模态白名单）拦截一切写/DDL/多语句/危险函数；
2. 零泄露安全隔离：浏览器下载模式产物落盘于 Layer 2 私有隔离目录（带 TTL 过期清理），对外 API、回执、SSE 与日志绝不暴露物理路径；
3. 双轨极速导出：优先调度 Rust Sidecar；内置纯 Python 回退通道同样对华为 DWS/PGSQL 启用 `psycopg2 copy_expert("COPY (...) TO STDOUT")` 零解析直出或流式转码，对 Inceptor/MySQL/SQLite/JDBC 启用流式分页批读 + 原子 `.tmp -> fsync -> rename` 落盘与单遍流式 SHA-256 存证。
"""

from __future__ import annotations

import codecs
import csv
import datetime
import gzip
import hashlib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple
from urllib.parse import quote as _url_quote

from .db_session import open_readonly_conn
from .diagnostics import extract_exception_diagnostics, sanitize_diagnostic_text
from .engines.base import BaseProtocolAdapter, CancelToken, JobAbortedError, _tag_exc
from .engines.pg_dws import (
    CopyPipeUnsupportedError,
    _copy_expert_buffered,
    _ensure_standard_conforming_strings,
    _is_copy_syntax_error,
)
from .masking import has_active_masking, render_sql_variables
from .sidecar_bridge import _is_under_private_dir, _parse_sidecar_semver, _subprocess_creationflags
from .type_mapper import normalize_dialect

CSV_EXPORT_TTL_SECONDS = 72 * 3600
VALID_EXPORT_ENCODINGS = ("utf-8-bom", "utf-8", "gb18030", "utf-16le")
VALID_OVERWRITE_POLICIES = ("rename", "overwrite")

_SAFE_FILE_SLUG_RE = re.compile(r"[^a-zA-Z0-9_\u4e00-\u9fff.-]+")
_DOLLAR_TAG_RE = re.compile(r"^\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")

_EXPORT_BANNED_WORDS = frozenset(
    {
        "INSERT",
        "UPDATE",
        "DELETE",
        "MERGE",
        "UPSERT",
        "DROP",
        "ALTER",
        "CREATE",
        "RENAME",
        "GRANT",
        "REVOKE",
        "VACUUM",
        "ANALYZE",
        "CALL",
        "EXEC",
        "EXECUTE",
        "PREPARE",
        "DEALLOCATE",
        "COPY",
        "UNLOAD",
        "LOAD",
        "ATTACH",
        "DETACH",
        "REINDEX",
        "PRAGMA",
        "BEGIN",
        "START",
        "COMMIT",
        "ROLLBACK",
        "SAVEPOINT",
        "RELEASE",
        "DECLARE",
        "HANDLER",
        "DO",
        "USE",
        "KILL",
        "SHUTDOWN",
        "FLUSH",
        "RESET",
        "PURGE",
        "OPTIMIZE",
        "REPAIR",
        "CHECKPOINT",
        "CLUSTER",
        "LISTEN",
        "NOTIFY",
        "UNLISTEN",
        "IMPORT",
        "EXPORT",
        "LOCK",
        "INTO",
    }
)

_EXPORT_DANGEROUS_FUNCS = frozenset(
    {
        "PG_TERMINATE_BACKEND",
        "PG_CANCEL_BACKEND",
        "PG_RELOAD_CONF",
        "PG_READ_FILE",
        "PG_READ_BINARY_FILE",
        "PG_LS_DIR",
        "PG_SLEEP",
        "PG_SLEEP_FOR",
        "PG_SLEEP_UNTIL",
        "PG_ADVISORY_LOCK",
        "PG_ADVISORY_XACT_LOCK",
        "LO_IMPORT",
        "LO_EXPORT",
        "LO_UNLINK",
        "DBLINK",
        "DBLINK_EXEC",
        "SET_CONFIG",
        "SLEEP",
        "BENCHMARK",
        "LOAD_FILE",
        "GET_LOCK",
        "LOAD_EXTENSION",
        "WRITEFILE",
        "READFILE",
        "XP_CMDSHELL",
        "SP_OACREATE",
    }
)

_EXPORT_DANGEROUS_PKGS = frozenset(
    {
        "UTL_FILE",
        "UTL_HTTP",
        "UTL_TCP",
        "UTL_SMTP",
        "DBMS_LOCK",
        "DBMS_SESSION",
        "DBMS_SCHEDULER",
        "DBMS_JOB",
        "DBMS_SQL",
    }
)


# =========================================================================
# 1. 参数规范化与安全文件名
# =========================================================================


def normalize_export_encoding(raw: Any) -> str:
    s = str(raw or "utf-8-bom").strip().lower().replace("_", "-")
    if s in ("", "utf-8-bom", "utf8-bom", "utf-8-sig", "utf8-sig", "bom"):
        return "utf-8-bom"
    if s in ("utf-8", "utf8"):
        return "utf-8"
    if s in ("gb18030", "gbk", "gb2312", "cp936"):
        return "gb18030"
    if s in ("utf-16le", "utf-16-le", "utf-16", "utf16"):
        return "utf-16le"
    raise ValueError(f"不支持的 CSV 导出编码: {raw}（支持 utf-8-bom / utf-8 / gb18030 / utf-16le）")


def normalize_export_delimiter(raw: Any) -> str:
    if raw is None or raw == "":
        return ","
    s = str(raw)
    low = s.strip().lower()
    if low in ("\\t", "tab", "tsv"):
        return "\t"
    if low in ("\\x01", "\\001", "soh", "hive"):
        return "\x01"
    if low == "space":
        return " "
    if s in ("\t", "\x01", ",", "|", ";", ":"):
        return s
    return s[0]


def normalize_export_compression(raw: Any) -> str:
    s = str(raw or "none").strip().lower()
    if s in ("", "none", "plain", "raw"):
        return "none"
    if s in ("gzip", "gz"):
        return "gzip"
    raise ValueError(f"不支持的 CSV 导出压缩格式: {raw}（支持 none / gzip）")


def normalize_export_line_ending(raw: Any) -> str:
    s = str(raw or "lf").strip().lower()
    if s in ("crlf", "\\r\\n", "\r\n", "windows", "win"):
        return "crlf"
    return "lf"


def normalize_export_options(raw_opts: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """规整导出配置字典，确保后端、Rust Sidecar 与前端契约 100% 一致."""
    o = dict(raw_opts or {})
    output_path = str(o.get("output_path") or "").strip()
    raw_mode = str(o.get("output_mode") or "").strip().lower()
    if raw_mode in ("local", "managed"):
        output_mode = raw_mode
    else:
        output_mode = "local" if output_path else "managed"

    encoding = normalize_export_encoding(o.get("encoding", "utf-8-bom"))
    delimiter = normalize_export_delimiter(o.get("delimiter", ","))
    raw_quote = o.get("quote_char")
    if raw_quote is None:
        quote_char = '"'
    else:
        qs = str(raw_quote)
        quote_char = qs[0] if qs else ""
    raw_esc = str(o.get("escape_char") or "")
    escape_char = raw_esc[0] if raw_esc else ""
    include_header = bool(o.get("include_header", True))
    null_token = str(o.get("null_token") if o.get("null_token") is not None else "")
    line_ending = normalize_export_line_ending(o.get("line_ending", "lf"))
    compression = normalize_export_compression(o.get("compression", "none"))
    try:
        split_rows = max(0, int(o.get("split_rows") or 0))
    except Exception:
        split_rows = 0
    ow = str(o.get("overwrite_policy") or "rename").strip().lower()
    overwrite_policy = ow if ow in VALID_OVERWRITE_POLICIES else "rename"
    filename_template = str(o.get("filename_template") or "{table}.csv").strip() or "{table}.csv"
    allow_zero_parse = bool(o.get("allow_zero_parse", True))

    return {
        "output_mode": output_mode,
        "output_path": output_path,
        "filename_template": filename_template,
        "encoding": encoding,
        "delimiter": delimiter,
        "quote_char": quote_char,
        "escape_char": escape_char,
        "include_header": include_header,
        "null_token": null_token,
        "line_ending": line_ending,
        "compression": compression,
        "split_rows": split_rows,
        "overwrite_policy": overwrite_policy,
        "allow_zero_parse": allow_zero_parse,
    }


def _safe_export_filename(name: str, *, compression: str = "none") -> str:
    base = os.path.basename(str(name or "export.csv").replace("\\", "/")).strip()
    base = base.replace("..", "_")
    cleaned = _SAFE_FILE_SLUG_RE.sub("_", base).strip("._") or "export"
    cleaned = cleaned[:140]
    low = cleaned.lower()
    if compression == "gzip":
        if low.endswith(".csv.gz") or low.endswith(".tsv.gz"):
            return cleaned
        if low.endswith(".gz"):
            return cleaned
        if low.endswith(".csv") or low.endswith(".tsv") or low.endswith(".txt"):
            return cleaned + ".gz"
        return cleaned + ".csv.gz"
    if low.endswith(".csv.gz"):
        cleaned = cleaned[:-3]
    elif not (low.endswith(".csv") or low.endswith(".tsv") or low.endswith(".txt")):
        cleaned = cleaned + ".csv"
    return cleaned


def build_suggested_export_filename(
    schema_name: str,
    table_name: str,
    *,
    template: str = "",
    compression: str = "none",
    variables: Optional[Dict[str, Any]] = None,
    is_sql: bool = False,
    multi_schema_dup: bool = False,
) -> str:
    vars_map = dict(variables or {})
    biz_date = str(vars_map.get("biz_date") or datetime.date.today().strftime("%Y%m%d")).strip()
    sch = re.sub(r"[^a-zA-Z0-9_\u4e00-\u9fff-]+", "_", str(schema_name or "").strip()).strip("_")
    tbl = re.sub(r"[^a-zA-Z0-9_\u4e00-\u9fff-]+", "_", str(table_name or "").strip()).strip("_")
    if is_sql and not tbl:
        tbl = f"query_export_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}"
    if not tbl:
        tbl = "export"

    tpl = str(template or "").strip()
    if tpl:
        rendered = tpl.replace("${biz_date}", biz_date).replace("{biz_date}", biz_date)
        rendered = rendered.replace("{schema}", sch or "default").replace("{table}", tbl)
        for k, v in vars_map.items():
            rendered = rendered.replace("${" + str(k) + "}", str(v)).replace("{" + str(k) + "}", str(v))
        if multi_schema_dup and sch and sch.lower() not in rendered.lower():
            rendered = f"{sch}.{rendered}"
        return _safe_export_filename(rendered, compression=compression)

    base = f"{sch}.{tbl}" if (multi_schema_dup and sch) else tbl
    return _safe_export_filename(base, compression=compression)


# =========================================================================
# 2. 只读 SQL 词法白名单护栏（平台底座 ReadOnlySqlGuard + 离线双模态兜底）
# =========================================================================


def _lex_readonly_tokens(sql: str, *, backslash_escape: bool) -> List[Tuple[str, str, str, int]]:
    """双模态确定性 SQL 词法扫描器，返回 [(kind, upper, raw, pos)]."""
    tokens: List[Tuple[str, str, str, int]] = []
    n = len(sql)
    i = 0
    paren_depth = 0
    while i < n:
        ch = sql[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            nl = sql.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            if i + 2 < n and (sql[i + 2] == "!" or (sql[i + 2] in ("M", "m") and i + 3 < n and sql[i + 3] == "!")):
                raise ValueError("只读导出沙箱严禁使用可执行条件注释 (/*! ... */)")
            j = i + 2
            closed = False
            while j < n:
                if sql[j] == "/" and j + 1 < n and sql[j + 1] == "*":
                    raise ValueError("只读导出沙箱严禁使用嵌套块注释 (/* ... /*)")
                if sql[j] == "*" and j + 1 < n and sql[j + 1] == "/":
                    i = j + 2
                    closed = True
                    break
                j += 1
            if not closed:
                raise ValueError("SQL 存在未闭合的块注释 (/*)")
            continue
        if ch == "#":
            raise ValueError("只读导出沙箱禁止在字符串外使用 '#' 非标准注释符号")
        if ch == "$":
            if _DOLLAR_TAG_RE.match(sql[i:]):
                raise ValueError("只读导出沙箱严禁使用 Dollar-Quoting ($$) 语法")
            raise ValueError("只读导出沙箱禁止在字符串外使用 '$' 特殊语法（如引用变量请确认参数已提供）")
        if ch == "'" or (ch in ("E", "e", "N", "n", "X", "x", "B", "b") and i + 1 < n and sql[i + 1] == "'"):
            start = i
            if ch != "'":
                i += 1
            i += 1
            closed = False
            while i < n:
                c2 = sql[i]
                if backslash_escape and c2 == "\\" and i + 1 < n:
                    i += 2
                    continue
                if c2 == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise ValueError("SQL 存在未闭合的单引号字符串")
            raw_s = sql[start:i]
            tokens.append(("STRING", "", raw_s, start))
            continue
        if ch in ('"', "`"):
            q = ch
            start = i
            i += 1
            closed = False
            while i < n:
                c2 = sql[i]
                if c2 == q:
                    if i + 1 < n and sql[i + 1] == q:
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise ValueError(f"SQL 存在未闭合的标识符引号 ({q})")
            inner = sql[start + 1 : i - 1].replace(q + q, q)
            tokens.append(("QIDENT", inner.upper(), inner, start))
            continue
        if ch == ";":
            tokens.append(("SEMI", ";", ";", i))
            i += 1
            continue
        if ch == "(":
            paren_depth += 1
            tokens.append(("LP", "(", "(", i))
            i += 1
            continue
        if ch == ")":
            paren_depth -= 1
            if paren_depth < 0:
                raise ValueError("SQL 存在多余的右括号 ')'")
            tokens.append(("RP", ")", ")", i))
            i += 1
            continue
        if ch == ".":
            tokens.append(("DOT", ".", ".", i))
            i += 1
            continue
        if ch == ",":
            tokens.append(("COMMA", ",", ",", i))
            i += 1
            continue
        if ch.isalpha() or ch == "_":
            start = i
            i += 1
            while i < n and (sql[i].isalnum() or sql[i] in ("_", "$")):
                i += 1
            w = sql[start:i]
            tokens.append(("WORD", w.upper(), w, start))
            continue
        if ch.isdigit():
            start = i
            i += 1
            while i < n and (sql[i].isalnum() or sql[i] == "."):
                i += 1
            tokens.append(("NUMBER", sql[start:i], sql[start:i], start))
            continue
        tokens.append(("OP", ch, ch, i))
        i += 1

    if paren_depth != 0:
        raise ValueError("SQL 存在未闭合的左括号 '('")
    return tokens


def _validate_export_token_stream(tokens: Sequence[Tuple[str, str, str, int]]) -> None:
    if not tokens:
        raise ValueError("自定义导出 SQL 不能为空")
    working = list(tokens)
    if working[-1][0] == "SEMI":
        working = working[:-1]
    if not working:
        raise ValueError("自定义导出 SQL 不能为空")
    for tok in working:
        if tok[0] == "SEMI":
            raise ValueError("只读导出沙箱仅允许执行单条 SELECT / WITH 查询，禁止分号堆叠多语句")

    first = working[0]
    if first[0] != "WORD" or first[1] not in ("SELECT", "WITH"):
        raise ValueError(f"CSV 导出仅允许只读 SELECT 或 WITH ... SELECT 查询，已拦截起始关键字: [{first[2]}]")

    total = len(working)
    for idx, (kind, upper, raw, _pos) in enumerate(working):
        prev_tok = working[idx - 1] if idx > 0 else None
        next_tok = working[idx + 1] if idx + 1 < total else None

        if kind in ("WORD", "QIDENT") and next_tok is not None and next_tok[0] == "LP":
            if upper in _EXPORT_DANGEROUS_FUNCS:
                raise ValueError(f"只读导出沙箱禁止调用高危系统函数: {raw}()")
        if kind in ("WORD", "QIDENT") and next_tok is not None and next_tok[0] == "DOT":
            if upper in _EXPORT_DANGEROUS_PKGS:
                raise ValueError(f"只读导出沙箱禁止访问高危系统包: {raw}")

        if kind != "WORD":
            continue
        if upper in _EXPORT_BANNED_WORDS:
            raise ValueError(f"只读导出沙箱严禁出现写操作或控制关键字: [{raw}]")
        if upper in ("REPLACE", "TRUNCATE"):
            if idx == 0 or next_tok is None or next_tok[0] != "LP":
                raise ValueError(f"只读导出沙箱严禁执行 [{raw}] 写/清空表操作")
        if upper == "SET":
            if prev_tok is None or prev_tok[0] != "WORD" or prev_tok[1] != "CHARACTER":
                raise ValueError("只读导出沙箱严禁执行 SET 会话修改操作")
        if upper == "FOR" and next_tok is not None and next_tok[0] == "WORD":
            if next_tok[1] == "SHARE":
                raise ValueError("只读导出沙箱禁止使用 FOR SHARE 行级加锁子句")
            if (
                next_tok[1] == "KEY"
                and idx + 2 < total
                and working[idx + 2][0] == "WORD"
                and working[idx + 2][1] == "SHARE"
            ):
                raise ValueError("只读导出沙箱禁止使用 FOR KEY SHARE 行级加锁子句")


def validate_readonly_export_sql(
    sql: str,
    *,
    db_type: str = "",
    variables: Optional[Dict[str, Any]] = None,
) -> str:
    """严格校验自定义导出 SQL，先渲染参数再经由平台 ReadOnlySqlGuard 与双模态词法白名单检验."""
    if not isinstance(sql, str):
        raise ValueError("自定义导出 SQL 必须为字符串")
    if "\x00" in sql:
        raise ValueError("SQL 包含非法空字节 (NUL)")
    rendered = render_sql_variables(sql, variables or {}).strip()
    if not rendered:
        raise ValueError("自定义导出 SQL 不能为空")

    # 1. 若运行在真实 Data.O.G 平台内，优先调用底座 ReadOnlySqlGuard
    try:
        from core.platform.readonly_guard import validate_readonly_sql as _platform_validate  # type: ignore

        rendered = _platform_validate(rendered, db_type=db_type)
    except ImportError:
        pass

    # 2. 强制双模态词法校验并收紧至仅放行 SELECT / WITH（排除 SHOW / DESCRIBE / EXPLAIN）
    toks_ansi = _lex_readonly_tokens(rendered, backslash_escape=False)
    toks_bs = _lex_readonly_tokens(rendered, backslash_escape=True)
    _validate_export_token_stream(toks_ansi)
    _validate_export_token_stream(toks_bs)

    result_sql = rendered
    if toks_ansi and toks_ansi[-1][0] == "SEMI":
        result_sql = rendered[: toks_ansi[-1][3]].rstrip()
    return result_sql


def validate_export_where_clause(where_sql: str, *, variables: Optional[Dict[str, Any]] = None) -> str:
    """校验按表导出时的 WHERE 过滤条件，防止通过条件框注入多语句或写操作."""
    raw = str(where_sql or "").strip()
    if not raw:
        return ""
    rendered = render_sql_variables(raw, variables or {}).strip()
    if not rendered:
        return ""
    # 借用完整 SELECT 包装校验 WHERE 词法安全性
    validate_readonly_export_sql(f"SELECT 1 FROM _dog_where_check WHERE {rendered}")
    return rendered


# =========================================================================
# 3. 操作系统原生保存位置选择框 & 文件夹定位
# =========================================================================


def is_native_dialog_supported() -> bool:
    """探测当前运行环境是否支持 OS 原生文件/目录选择弹窗."""
    if str(os.environ.get("DATAOG_DISABLE_NATIVE_DIALOG") or "").strip().lower() in ("1", "true", "yes"):
        return False
    if str(os.environ.get("CI") or "").strip().lower() == "true":
        return False
    if os.name == "nt":
        return True
    if sys.platform == "darwin":
        return bool(shutil.which("osascript"))
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return bool(shutil.which("zenity") or shutil.which("kdialog"))
    return False


def pick_local_export_output(mode: str = "file", default_name: str = "export.csv") -> Dict[str, Any]:
    """调用操作系统原生保存文件/选择目录弹窗（无头或沙箱环境下优雅返回 supported=False）."""
    eff_mode = "folder" if str(mode or "file").strip().lower() in ("folder", "dir", "directory") else "file"
    safe_def = _safe_export_filename(default_name or "export.csv", compression="none")
    if not is_native_dialog_supported():
        return {
            "ok": True,
            "supported": False,
            "cancelled": False,
            "path": "",
            "display_name": "",
            "mode": eff_mode,
        }

    try:
        if os.name == "nt":
            return _pick_windows_output(eff_mode, safe_def)
        if sys.platform == "darwin":
            return _pick_macos_output(eff_mode, safe_def)
        return _pick_linux_output(eff_mode, safe_def)
    except Exception:
        return {
            "ok": True,
            "supported": False,
            "cancelled": False,
            "path": "",
            "display_name": "",
            "mode": eff_mode,
        }


def _pick_macos_output(mode: str, default_name: str) -> Dict[str, Any]:
    escaped_name = default_name.replace("\\", "").replace('"', "")
    if mode == "folder":
        script = (
            'try\n'
            '  set f to choose folder with prompt "选择 CSV 导出保存目录"\n'
            '  return POSIX path of f\n'
            'on error number -128\n'
            '  return "__CANCELLED__"\n'
            'end try\n'
        )
    else:
        script = (
            'try\n'
            f'  set f to choose file name with prompt "选择 CSV 导出保存位置" default name "{escaped_name}"\n'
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
        return {"ok": True, "supported": False, "cancelled": False, "path": "", "display_name": "", "mode": mode}
    if not out or out == "__CANCELLED__":
        return {"ok": True, "supported": True, "cancelled": True, "path": "", "display_name": "", "mode": mode}
    clean = out.rstrip("/") if mode == "folder" and len(out) > 1 else out
    return {
        "ok": True,
        "supported": True,
        "cancelled": False,
        "path": clean,
        "display_name": os.path.basename(clean) or clean,
        "mode": mode,
    }


def _pick_windows_output(mode: str, default_name: str) -> Dict[str, Any]:
    if mode == "folder":
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "$d.Description = '选择 CSV 导出保存目录'; "
            "if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.SelectedPath } "
            "else { Write-Output '__CANCELLED__' }"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-STA", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
            creationflags=_subprocess_creationflags(),
        )
        out = (proc.stdout or "").strip()
        if proc.returncode != 0:
            return {"ok": True, "supported": False, "cancelled": False, "path": "", "display_name": "", "mode": mode}
        if not out or out == "__CANCELLED__":
            return {"ok": True, "supported": True, "cancelled": True, "path": "", "display_name": "", "mode": mode}
        return {
            "ok": True,
            "supported": True,
            "cancelled": False,
            "path": out,
            "display_name": os.path.basename(out) or out,
            "mode": mode,
        }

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

    buf = ctypes.create_unicode_buffer(default_name, 4096)
    flt = "CSV 数据文件 (*.csv)\0*.csv\0Gzip 压缩 CSV (*.csv.gz)\0*.gz\0所有文件 (*.*)\0*.*\0\0"
    ofn = OPENFILENAMEW()
    ofn.lStructSize = ctypes.sizeof(OPENFILENAMEW)
    ofn.lpstrFilter = flt
    ofn.lpstrFile = ctypes.cast(buf, wintypes.LPWSTR)
    ofn.nMaxFile = len(buf)
    ofn.lpstrTitle = "选择 CSV 导出保存位置"
    ofn.lpstrDefExt = "csv"
    # OFN_PATHMUSTEXIST (0x800) | OFN_NOCHANGEDIR (0x8) | OFN_OVERWRITEPROMPT (0x2)
    ofn.Flags = 0x00000800 | 0x00000008 | 0x00000002
    ok = ctypes.windll.comdlg32.GetSaveFileNameW(ctypes.byref(ofn))  # type: ignore[attr-defined]
    if ok:
        picked = str(buf.value or "").strip()
        return {
            "ok": True,
            "supported": True,
            "cancelled": not bool(picked),
            "path": picked,
            "display_name": os.path.basename(picked) or picked,
            "mode": mode,
        }
    return {"ok": True, "supported": True, "cancelled": True, "path": "", "display_name": "", "mode": mode}


def _pick_linux_output(mode: str, default_name: str) -> Dict[str, Any]:
    cmds = (
        [
            ["zenity", "--file-selection", "--directory", "--title=选择 CSV 导出保存目录"],
            ["kdialog", "--getexistingdirectory", os.path.expanduser("~")],
        ]
        if mode == "folder"
        else [
            [
                "zenity",
                "--file-selection",
                "--save",
                "--confirm-overwrite",
                f"--filename={os.path.join(os.path.expanduser('~'), default_name)}",
                "--title=选择 CSV 导出保存位置",
            ],
            ["kdialog", "--getsavefilename", os.path.join(os.path.expanduser("~"), default_name), "*.csv *.csv.gz"],
        ]
    )
    for cmd in cmds:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
            if proc.returncode == 0 and (proc.stdout or "").strip():
                p = proc.stdout.strip()
                return {
                    "ok": True,
                    "supported": True,
                    "cancelled": False,
                    "path": p,
                    "display_name": os.path.basename(p) or p,
                    "mode": mode,
                }
            if proc.returncode == 1:
                return {"ok": True, "supported": True, "cancelled": True, "path": "", "display_name": "", "mode": mode}
        except FileNotFoundError:
            continue
    return {"ok": True, "supported": False, "cancelled": False, "path": "", "display_name": "", "mode": mode}


def reveal_local_path_in_os(store: Any, abs_path: str) -> Dict[str, Any]:
    """在系统 Finder / 资源管理器中定位并高亮本地导出文件（严禁对 Layer 2 私有路径放行）."""
    clean = os.path.abspath(str(abs_path or "").strip())
    if not clean or not os.path.exists(clean):
        raise ValueError("导出文件或目录已不存在，无法在系统中打开")
    if _is_under_private_dir(store, clean):
        raise PermissionError("托管下载文件位于内部隔离区，请使用「下载 CSV」按钮获取")

    fname = os.path.basename(clean) or clean
    if not is_native_dialog_supported():
        return {"ok": True, "revealed": False, "file_name": fname}

    try:
        if sys.platform == "darwin":
            cmd = ["open", "-R", clean] if os.path.isfile(clean) else ["open", clean]
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {"ok": True, "revealed": True, "file_name": fname}
        if os.name == "nt":
            cmd = ["explorer", f"/select,{clean}"] if os.path.isfile(clean) else ["explorer", clean]
            subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_subprocess_creationflags(),
            )
            return {"ok": True, "revealed": True, "file_name": fname}
        target_dir = os.path.dirname(clean) if os.path.isfile(clean) else clean
        subprocess.Popen(["xdg-open", target_dir], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "revealed": True, "file_name": fname}
    except Exception:
        return {"ok": True, "revealed": False, "file_name": fname}


# =========================================================================
# 4. Layer 2 托管导出目录管理（TTL 清理 + 严禁路径泄露）
# =========================================================================


def _resolve_managed_export_root(store: Any) -> str:
    priv_db = str(getattr(store, "private_db_path", "") or "").strip()
    if priv_db:
        base = os.path.dirname(os.path.abspath(priv_db))
    else:
        data_dir = str(getattr(store, "data_dir", "") or "").strip()
        base = os.path.abspath(data_dir) if data_dir else os.path.join(os.path.expanduser("~"), ".dataog_tmp")
    edir = os.path.join(base, "data_migrator_csv_exports")
    os.makedirs(edir, exist_ok=True)
    return edir


def sweep_stale_managed_exports(store: Any, max_age_sec: int = CSV_EXPORT_TTL_SECONDS) -> None:
    root = _resolve_managed_export_root(store)
    now = time.time()
    try:
        for entry in os.scandir(root):
            try:
                if (now - entry.stat().st_mtime) > max_age_sec:
                    if entry.is_dir():
                        shutil.rmtree(entry.path, ignore_errors=True)
                    else:
                        os.remove(entry.path)
            except Exception:
                pass
    except Exception:
        pass


def allocate_managed_job_dir(store: Any, job_id: str) -> str:
    sweep_stale_managed_exports(store)
    root = _resolve_managed_export_root(store)
    safe_jid = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(job_id or "export")).strip("_") or "export"
    jdir = os.path.join(root, safe_jid)
    os.makedirs(jdir, exist_ok=True)
    return jdir


def resolve_export_output_target(
    store: Any,
    *,
    job_id: str,
    export_opts: Dict[str, Any],
    schema_name: str,
    table_name: str,
    output_filename: str = "",
    table_count: int = 1,
    variables: Optional[Dict[str, Any]] = None,
    is_sql: bool = False,
    multi_schema_dup: bool = False,
    used_names: Optional[set[str]] = None,
) -> Tuple[str, str, bool]:
    """为单张导出表解析最终磁盘写入路径，返回 `(abs_output_path, display_name, is_managed)`."""
    opts = normalize_export_options(export_opts)
    comp = opts["compression"]
    out_mode = opts["output_mode"]
    raw_out_path = opts["output_path"]

    if output_filename:
        fname = _safe_export_filename(output_filename, compression=comp)
    else:
        fname = build_suggested_export_filename(
            schema_name,
            table_name,
            template=opts["filename_template"],
            compression=comp,
            variables=variables,
            is_sql=is_sql,
            multi_schema_dup=multi_schema_dup,
        )

    if used_names is not None:
        base_fname = fname
        idx_dup = 2
        while fname.lower() in used_names:
            stem, ext = _split_csv_stem_ext(base_fname)
            fname = f"{stem}_{idx_dup}{ext}"
            idx_dup += 1
        used_names.add(fname.lower())

    if out_mode == "managed" or not raw_out_path:
        jdir = allocate_managed_job_dir(store, job_id)
        return os.path.join(jdir, fname), fname, True

    expanded = os.path.expanduser(raw_out_path.strip('"').strip("'"))
    abs_target = os.path.abspath(expanded)
    if _is_under_private_dir(store, abs_target):
        raise ValueError("出于安全隔离策略，禁止将本机导出路径指向 Data.O.G 内部私有目录，请另选目标位置")

    looks_like_dir = (
        table_count > 1
        or os.path.isdir(abs_target)
        or raw_out_path.endswith(("/", "\\"))
        or (not os.path.splitext(abs_target)[1])
    )
    if looks_like_dir:
        os.makedirs(abs_target, exist_ok=True)
        final_p = os.path.join(abs_target, fname)
        return final_p, fname, False

    parent_dir = os.path.dirname(abs_target)
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    if comp == "gzip" and not abs_target.lower().endswith(".gz"):
        abs_target = abs_target + ".gz"
    return abs_target, os.path.basename(abs_target) or fname, False


def sanitize_public_export_file(
    store: Any,
    raw_file: Dict[str, Any],
    *,
    table_key: str,
    output_mode: str,
    part_idx: int,
    encoding: str,
    compression: str,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """拆分为 `(public_entry, internal_entry)`：确保 Layer 2 私有路径绝不进入 public_entry."""
    abs_path = str(raw_file.get("file_path") or raw_file.get("abs_path") or "").strip()
    file_name = str(raw_file.get("file_name") or os.path.basename(abs_path) or f"export_{part_idx}.csv").strip()
    is_managed = (output_mode != "local") or (bool(abs_path) and _is_under_private_dir(store, abs_path))
    rows_n = int(raw_file.get("rows") or 0)
    bytes_n = int(raw_file.get("bytes") or 0)
    sha256_v = str(raw_file.get("sha256") or "")
    eff_comp = str(raw_file.get("compression") or compression or "none")
    eff_enc = str(raw_file.get("encoding") or encoding or "utf-8-bom")

    public_entry = {
        "part_idx": int(part_idx),
        "table_key": str(table_key or ""),
        "file_name": file_name,
        "rows": rows_n,
        "bytes": bytes_n,
        "sha256": sha256_v,
        "compression": eff_comp,
        "encoding": eff_enc,
        "output_mode": "managed" if is_managed else "local",
        "downloadable": bool(abs_path),
        "revealable": (not is_managed) and bool(abs_path),
        "display_path": "" if is_managed else abs_path,
    }
    internal_entry = {
        "part_idx": int(part_idx),
        "table_key": str(table_key or ""),
        "file_name": file_name,
        "abs_path": abs_path,
        "output_mode": "managed" if is_managed else "local",
        "compression": eff_comp,
        "encoding": eff_enc,
        "rows": rows_n,
        "bytes": bytes_n,
        "sha256": sha256_v,
    }
    return public_entry, internal_entry


# =========================================================================
# 5. 通道路由判定（Zero-Parse eligibility + 人类可读 reason / blockers）
# =========================================================================


def sidecar_supports_csv_export(sidecar_status: Optional[Dict[str, Any]]) -> bool:
    if not isinstance(sidecar_status, dict) or not sidecar_status.get("available"):
        return False
    caps = sidecar_status.get("capabilities") or {}
    if isinstance(caps, dict):
        if caps.get("csv_zero_parse_dws_copy_out") or caps.get("csv_multicore_transcode_export") or caps.get("csv_export"):
            return True
        feats = caps.get("features") or []
        if isinstance(feats, list):
            for f in feats:
                fs = str(f or "").lower()
                if "csv_zero_parse_dws_copy_out" in fs or "csv_multicore_transcode_export" in fs or "csv_export" in fs:
                    return True
    ver = _parse_sidecar_semver(str(sidecar_status.get("version") or ""))
    return ver >= (1, 8, 0)


def can_use_dws_zero_parse_export(
    *,
    src_db_type: str,
    export_opts: Dict[str, Any],
    column_mappings: Sequence[Dict[str, Any]],
) -> Tuple[bool, List[str]]:
    """判定是否满足华为 DWS / PGSQL 零解析 COPY TO STDOUT 直出条件，并返回阻塞因素清单."""
    dt = normalize_dialect(src_db_type)
    opts = normalize_export_options(export_opts)
    blockers: List[str] = []
    if dt not in ("DWS", "PGSQL", "KINGBASE"):
        blockers.append(f"源库方言为 {dt}，非 PostgreSQL / DWS 协议族")
        return False, blockers
    if not opts.get("allow_zero_parse", True):
        blockers.append("已手动关闭零解析直通")
    if opts["encoding"] not in ("utf-8", "utf-8-bom"):
        blockers.append(f"输出编码为 {opts['encoding'].upper()}（需流式转码）")
    if has_active_masking(column_mappings):
        blockers.append("已配置敏感列在线脱敏（需行级改写）")
    if opts["line_ending"] != "lf":
        blockers.append("换行符设为 CRLF（需行尾转换）")
    if int(opts.get("split_rows") or 0) > 0:
        blockers.append(f"已启用按 {int(opts['split_rows']):,} 行自动分卷")
    delim = opts["delimiter"]
    if len(delim) != 1 or ord(delim) >= 128 or delim in ("\r", "\n", "'", "\\"):
        blockers.append("自定义分隔符不兼容原生 COPY CSV 语法")
    quote_c = opts["quote_char"]
    if len(quote_c) != 1 or ord(quote_c) >= 128 or quote_c == delim or quote_c in ("\r", "\n", "'", "\\"):
        blockers.append("引号字符设置不兼容原生 COPY CSV 语法")
    esc_c = opts["escape_char"]
    if esc_c and (len(esc_c) != 1 or ord(esc_c) >= 128 or esc_c in ("\r", "\n", "'", "\\")):
        blockers.append("转义字符不兼容原生 COPY CSV 语法")
    null_t = opts["null_token"]
    if len(null_t) > 32 or "'" in null_t or "\n" in null_t or "\r" in null_t:
        blockers.append("NULL 占位符含特殊字符")
    return (len(blockers) == 0), blockers


def analyze_csv_export_route(
    *,
    src_profile: Any,
    export_opts: Dict[str, Any],
    column_mappings: Sequence[Dict[str, Any]],
    sidecar_status: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """评估 CSV 导出的最优引擎路由与人类可读原因."""
    from .planner import _is_rust_capable_profile

    dt = normalize_dialect(getattr(src_profile, "db_type", "SQLITE")) if src_profile else "SQLITE"
    rust_ok = sidecar_supports_csv_export(sidecar_status) and _is_rust_capable_profile(src_profile)
    zp_ok, blockers = can_use_dws_zero_parse_export(
        src_db_type=dt,
        export_opts=export_opts,
        column_mappings=column_mappings,
    )

    if rust_ok:
        if dt in ("DWS", "PGSQL", "KINGBASE"):
            if zp_ok:
                return {
                    "tier": 1,
                    "engine": "rust_sidecar",
                    "route_mode": "dws_zero_parse_copy_out",
                    "highway": f"Tier 1 · Rust {dt} 零解析 COPY TO STDOUT",
                    "zero_parse": True,
                    "reason": "满足零解析直出条件，CopyData 原始字节流直接写入磁盘/Gzip，零单元格反序列化开销",
                    "blockers": [],
                }
            return {
                "tier": 1,
                "engine": "rust_sidecar",
                "route_mode": "dws_transcode_copy_out",
                "highway": f"Tier 1 · Rust {dt} 多核转码 COPY 导出",
                "zero_parse": False,
                "reason": "走原生 COPY TO STDOUT 线协议拉流 + 多核借用解析、脱敏、转码与自动分卷落盘",
                "blockers": blockers,
            }
        if dt == "INCEPTOR":
            return {
                "tier": 1,
                "engine": "rust_sidecar",
                "route_mode": "inceptor_columnar_csv_export",
                "highway": "Tier 1 · Rust Inceptor HS2 列式高速流导出",
                "zero_parse": False,
                "reason": "复用 HS2-V6+ Zero-AST 列式 50,000 行大帧拉流 + 多核并发编码/脱敏/分卷直写",
                "blockers": [],
            }
        if dt in ("MYSQL", "OCEANBASE", "TIDB", "GBASE", "DORIS", "STARROCKS"):
            return {
                "tier": 1,
                "engine": "rust_sidecar",
                "route_mode": "mysql_streaming_csv_export",
                "highway": f"Tier 1 · Rust {dt} 流式高速 CSV 导出",
                "zero_parse": False,
                "reason": "原生二进制流式结果集 + 多核并发 CSV 编码、脱敏与原子落盘",
                "blockers": [],
            }
        return {
            "tier": 1,
            "engine": "rust_sidecar",
            "route_mode": "sqlite_streaming_csv_export",
            "highway": f"Tier 1 · Rust {dt} 流式高速 CSV 导出",
            "zero_parse": False,
            "reason": "Rust 原生只读流式拉取 + 零多余拷贝大缓冲直写磁盘",
            "blockers": [],
        }

    # Built-in Python fallback
    extra_blockers = list(blockers)
    if not sidecar_supports_csv_export(sidecar_status):
        extra_blockers.append("未启用支持 CSV 导出的 Rust Sidecar（使用内置高速回退通道）")
    if dt in ("DWS", "PGSQL", "KINGBASE"):
        if zp_ok:
            return {
                "tier": 2,
                "engine": "builtin",
                "route_mode": "dws_zero_parse_copy_out",
                "highway": f"Tier 2 · 内置 {dt} COPY TO STDOUT 直出",
                "zero_parse": True,
                "reason": "通过 psycopg2 copy_expert 直接将 COPY TO STDOUT 原始流写入大缓冲文件/Gzip",
                "blockers": extra_blockers,
            }
        return {
            "tier": 3,
            "engine": "builtin",
            "route_mode": "dws_transcode_copy_out",
            "highway": f"Tier 3 · 内置 {dt} COPY 转码流导出",
            "zero_parse": False,
            "reason": "通过 psycopg2 copy_expert 高速拉流并执行转码、脱敏或分卷落盘",
            "blockers": extra_blockers,
        }
    if dt == "INCEPTOR":
        return {
            "tier": 3,
            "engine": "builtin",
            "route_mode": "inceptor_columnar_csv_export",
            "highway": "Tier 3 · 内置 Inceptor 列式分页 CSV 导出",
            "zero_parse": False,
            "reason": "通过 InceptorThriftClient 真分页 FetchResults + NULL 位图解码流式写出 CSV",
            "blockers": extra_blockers,
        }
    return {
        "tier": 3,
        "engine": "builtin",
        "route_mode": "builtin_streaming_csv_export",
        "highway": f"Tier 3 · 内置 {dt} 流式 CSV 导出",
        "zero_parse": False,
        "reason": "通过只读流式游标分批读取并原子写出 CSV 文件",
        "blockers": extra_blockers,
    }


# =========================================================================
# 6. 原子流式 CSV 写入器（编码/BOM/分卷/Gzip/单遍 SHA-256/.tmp 清理）
# =========================================================================


def _split_csv_stem_ext(path: str) -> Tuple[str, str]:
    low = path.lower()
    for ext in (".csv.gz", ".tsv.gz", ".txt.gz", ".csv", ".tsv", ".txt", ".gz"):
        if low.endswith(ext):
            return path[: -len(ext)], path[-len(ext) :]
    stem, ext = os.path.splitext(path)
    return stem, ext or ".csv"


def _resolve_non_colliding_base(base_path: str, *, split_rows: int, overwrite_policy: str) -> str:
    if overwrite_policy != "rename":
        return base_path
    stem, ext = _split_csv_stem_ext(base_path)

    def _probe_path(cand_stem: str) -> str:
        if split_rows > 0:
            return f"{cand_stem}_part0001{ext}"
        return f"{cand_stem}{ext}"

    if not os.path.exists(_probe_path(stem)):
        return base_path
    idx = 1
    while True:
        cand_stem = f"{stem}_{idx}"
        if not os.path.exists(_probe_path(cand_stem)):
            return f"{cand_stem}{ext}"
        idx += 1


class _HashingFileWrapper(io.BufferedIOBase):
    """在单次顺序写入落盘时同步计算最终磁盘字节数与 SHA-256，避免二次重读大文件."""

    def __init__(self, raw_fh: Any) -> None:
        super().__init__()
        self._fh = raw_fh
        self._hasher = hashlib.sha256()
        self.bytes_written = 0

    def readable(self) -> bool:
        return False

    def writable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return False

    def write(self, data: Any) -> int:
        if not data:
            return 0
        mv = memoryview(data)
        nbytes = mv.nbytes
        self._hasher.update(mv)
        n = self._fh.write(mv)
        self.bytes_written += nbytes
        return n if isinstance(n, int) else nbytes

    def flush(self) -> None:
        if self._fh is not None and not getattr(self._fh, "closed", False):
            self._fh.flush()

    def close(self) -> None:
        if not self.closed:
            try:
                self.flush()
            finally:
                super().close()

    def fileno(self) -> int:
        return self._fh.fileno()

    def hexdigest(self) -> str:
        return self._hasher.hexdigest()


class _AtomicCsvPartWriter:
    """支持多编码(UTF-8 BOM/UTF-8/GB18030/UTF-16LE)、Gzip、按行分卷、原子落盘与实时 SHA-256 的高速 CSV 写入器."""

    def __init__(
        self,
        *,
        base_output_path: str,
        headers: Sequence[str],
        export_opts: Dict[str, Any],
        on_file_committed: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.opts = normalize_export_options(export_opts)
        self.headers = [str(h) for h in headers]
        self.on_file_committed = on_file_committed
        self.base_path = _resolve_non_colliding_base(
            base_output_path,
            split_rows=int(self.opts["split_rows"]),
            overwrite_policy=self.opts["overwrite_policy"],
        )
        self.stem, self.ext = _split_csv_stem_ext(self.base_path)
        self.split_rows = int(self.opts["split_rows"])
        self.encoding = self.opts["encoding"]
        self.compression = self.opts["compression"]
        self.include_header = bool(self.opts["include_header"])
        self.delimiter = self.opts["delimiter"]
        self.quote_char = self.opts["quote_char"]
        self.escape_char = self.opts["escape_char"]
        self.null_token = self.opts["null_token"]
        self.line_ending_str = "\r\n" if self.opts["line_ending"] == "crlf" else "\n"

        self._py_encoding = {
            "utf-8-bom": "utf-8",
            "utf-8": "utf-8",
            "gb18030": "gb18030",
            "utf-16le": "utf-16-le",
        }[self.encoding]
        self._bom_bytes = (
            codecs.BOM_UTF8
            if self.encoding == "utf-8-bom"
            else (codecs.BOM_UTF16_LE if self.encoding == "utf-16le" else b"")
        )

        self.committed_files: List[Dict[str, Any]] = []
        self.total_rows = 0
        self.total_bytes = 0

        self._part_num = 0
        self._part_rows = 0
        self._cur_final_path = ""
        self._cur_tmp_path = ""
        self._raw_fh: Any = None
        self._hash_wrap: Optional[_HashingFileWrapper] = None
        self._gz_fh: Any = None
        self._text_fh: Any = None
        self._csv_writer: Any = None
        self._last_reported_bytes = 0

    def _part_path(self, part_num: int) -> str:
        if self.split_rows > 0:
            return f"{self.stem}_part{part_num:04d}{self.ext}"
        return self.base_path

    def set_headers_if_empty(self, headers: Sequence[str]) -> None:
        if not self.headers and headers:
            self.headers = [str(h) for h in headers]

    def _open_next_part(self) -> None:
        self._part_num += 1
        self._part_rows = 0
        self._last_reported_bytes = 0
        self._cur_final_path = self._part_path(self._part_num)
        parent = os.path.dirname(os.path.abspath(self._cur_final_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._cur_tmp_path = f"{self._cur_final_path}.tmp.{os.getpid()}.{threading.get_ident()}"

        self._raw_fh = open(self._cur_tmp_path, "wb", buffering=2 * 1024 * 1024)
        self._hash_wrap = _HashingFileWrapper(self._raw_fh)
        bin_sink: Any = self._hash_wrap
        if self.compression == "gzip":
            self._gz_fh = gzip.GzipFile(filename="", mode="wb", fileobj=self._hash_wrap, compresslevel=5)
            bin_sink = self._gz_fh
        else:
            self._gz_fh = None

        if self._bom_bytes:
            bin_sink.write(self._bom_bytes)

        self._text_fh = io.TextIOWrapper(
            bin_sink,
            encoding=self._py_encoding,
            errors="replace",
            newline="",
            write_through=False,
        )
        writer_kwargs: Dict[str, Any] = {
            "delimiter": self.delimiter,
            "lineterminator": self.line_ending_str,
        }
        if self.quote_char:
            writer_kwargs["quotechar"] = self.quote_char
            writer_kwargs["quoting"] = csv.QUOTE_MINIMAL
            if self.escape_char and self.escape_char != self.quote_char:
                writer_kwargs["escapechar"] = self.escape_char
                writer_kwargs["doublequote"] = False
            else:
                writer_kwargs["doublequote"] = True
        else:
            writer_kwargs["quoting"] = csv.QUOTE_NONE
            writer_kwargs["escapechar"] = self.escape_char or "\\"
        self._csv_writer = csv.writer(self._text_fh, **writer_kwargs)

        if self.include_header and self.headers:
            self._csv_writer.writerow(self.headers)

    def _format_cell(self, val: Any) -> str:
        if val is None:
            return self.null_token
        if isinstance(val, bool):
            return "true" if val else "false"
        if isinstance(val, (bytes, bytearray, memoryview)):
            raw_b = bytes(val)
            try:
                return raw_b.decode("utf-8")
            except UnicodeDecodeError:
                return "\\x" + raw_b.hex()
        return str(val)

    def write_row(self, row: Sequence[Any]) -> int:
        """写入单行，返回自上次查询后的增量字节估计."""
        if self._csv_writer is None:
            self._open_next_part()
        self._csv_writer.writerow([self._format_cell(v) for v in row])
        self._part_rows += 1
        self.total_rows += 1

        delta_bytes = 0
        if self._hash_wrap is not None:
            cur_b = self._hash_wrap.bytes_written
            if cur_b > self._last_reported_bytes:
                delta_bytes = cur_b - self._last_reported_bytes
                self._last_reported_bytes = cur_b

        if self.split_rows > 0 and self._part_rows >= self.split_rows:
            self._commit_current_part()
        return delta_bytes

    def _commit_current_part(self) -> Optional[Dict[str, Any]]:
        if self._raw_fh is None:
            return None
        tmp_p = self._cur_tmp_path
        final_p = self._cur_final_path
        part_rows = self._part_rows
        part_num = self._part_num
        try:
            if self._text_fh is not None:
                self._text_fh.flush()
                try:
                    self._text_fh.detach()
                except Exception:
                    pass
                self._text_fh = None
            if self._gz_fh is not None:
                self._gz_fh.close()
                self._gz_fh = None
            assert self._hash_wrap is not None
            self._hash_wrap.flush()
            os.fsync(self._raw_fh.fileno())
            size_bytes = self._hash_wrap.bytes_written
            digest = self._hash_wrap.hexdigest()
            self._hash_wrap.close()
            self._raw_fh.close()
            self._raw_fh = None
            self._hash_wrap = None
            self._csv_writer = None

            os.replace(tmp_p, final_p)
            self.total_bytes += size_bytes
            info = {
                "part_idx": part_num,
                "file_path": final_p,
                "file_name": os.path.basename(final_p),
                "rows": part_rows,
                "bytes": size_bytes,
                "sha256": digest,
                "compression": self.compression,
                "encoding": self.encoding,
            }
            self.committed_files.append(info)
            if self.on_file_committed is not None:
                self.on_file_committed(info)
            return info
        except BaseException:
            self.abort()
            raise

    def finish(self) -> List[Dict[str, Any]]:
        """收尾提交当前未关闭分卷；若全程 0 行则仍原子写出 1 个含表头/BOM 的合法 CSV."""
        if self._raw_fh is None and not self.committed_files:
            self._open_next_part()
        if self._raw_fh is not None:
            self._commit_current_part()
        return list(self.committed_files)

    def abort(self) -> None:
        """中止并彻底清理未提交的 `.tmp` 临时文件."""
        tmp_p = self._cur_tmp_path
        for handle in (self._text_fh, self._gz_fh, self._raw_fh):
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass
        self._text_fh = None
        self._gz_fh = None
        self._raw_fh = None
        self._hash_wrap = None
        self._csv_writer = None
        if tmp_p and os.path.exists(tmp_p):
            try:
                os.remove(tmp_p)
            except Exception:
                pass


# =========================================================================
# 7. 内置 Python 高速 CSV 导出执行器（DWS COPY TO STDOUT + 全库流式通道）
# =========================================================================


def _quote_pg_copy_literal(val: str) -> str:
    return "'" + str(val).replace("'", "''") + "'"


def _build_pg_copy_out_sql(
    select_sql: str,
    *,
    header: bool,
    delimiter: str,
    null_token: str,
    quote_char: str,
    escape_char: str,
    legacy: bool = False,
) -> str:
    delim_lit = _quote_pg_copy_literal(delimiter)
    null_lit = _quote_pg_copy_literal(null_token)
    quote_lit = _quote_pg_copy_literal(quote_char or '"')
    esc_lit = _quote_pg_copy_literal(escape_char or quote_char or '"')
    if legacy:
        hdr_part = " HEADER" if header else ""
        return (
            f"COPY ({select_sql}) TO STDOUT CSV{hdr_part}"
            f" DELIMITER {delim_lit} NULL {null_lit} QUOTE {quote_lit} ESCAPE {esc_lit}"
        )
    hdr_val = "true" if header else "false"
    return (
        f"COPY ({select_sql}) TO STDOUT WITH ("
        f"FORMAT csv, HEADER {hdr_val}, DELIMITER {delim_lit}, NULL {null_lit}, "
        f"QUOTE {quote_lit}, ESCAPE {esc_lit}, ENCODING 'UTF8')"
    )


def _format_single_csv_header_bytes(headers: Sequence[str], *, delimiter: str, quote_char: str, escape_char: str) -> bytes:
    sio = io.StringIO()
    kwargs: Dict[str, Any] = {"delimiter": delimiter, "lineterminator": "\n"}
    if quote_char:
        kwargs["quotechar"] = quote_char
        kwargs["quoting"] = csv.QUOTE_MINIMAL
        if escape_char and escape_char != quote_char:
            kwargs["escapechar"] = escape_char
            kwargs["doublequote"] = False
        else:
            kwargs["doublequote"] = True
    else:
        kwargs["quoting"] = csv.QUOTE_NONE
        kwargs["escapechar"] = escape_char or "\\"
    csv.writer(sio, **kwargs).writerow([str(h) for h in headers])
    return sio.getvalue().encode("utf-8")


class _DirectCopyToFileSink:
    """psycopg2 copy_expert 零解析直写接收器：单遍计数 + 实时进度回调 + 取消响应."""

    def __init__(
        self,
        *,
        bin_sink: Any,
        quote_byte: int,
        skip_first_line_count: bool,
        cancel_token: CancelToken,
        on_progress: Optional[Callable[[int, int, int], None]] = None,
    ) -> None:
        self._sink = bin_sink
        self._quote_byte = quote_byte
        self._skip_first = skip_first_line_count
        self._cancel = cancel_token
        self._on_progress = on_progress
        self._in_quotes = False
        self.rows_written = 0
        self.raw_bytes = 0
        self._pending_rows = 0
        self._pending_bytes = 0

    def write(self, data: Any) -> int:
        if self._cancel.abort_requested:
            raise JobAbortedError("任务已强行中止")
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        if not raw:
            return 0
        self._sink.write(raw)
        self.raw_bytes += len(raw)

        # 快速路径：当前不在引号内且本块不含引号字节，直接 C 层 count(b"\n")
        q_bytes = bytes((self._quote_byte,))
        if not self._in_quotes and q_bytes not in raw:
            lines = raw.count(b"\n")
        else:
            lines = 0
            qb = self._quote_byte
            for b in raw:
                if b == qb:
                    self._in_quotes = not self._in_quotes
                elif b == 10 and not self._in_quotes:
                    lines += 1

        if self._skip_first and lines > 0:
            lines -= 1
            self._skip_first = False

        self.rows_written += lines
        self._pending_rows += lines
        self._pending_bytes += len(raw)
        if self._on_progress is not None and (self._pending_bytes >= 256 * 1024 or self._pending_rows >= 5000):
            self._on_progress(self._pending_rows, self._pending_bytes, 0)
            self._pending_rows = 0
            self._pending_bytes = 0
        return len(raw)

    def flush(self) -> None:
        if self._on_progress is not None and (self._pending_rows > 0 or self._pending_bytes > 0):
            self._on_progress(self._pending_rows, self._pending_bytes, 0)
            self._pending_rows = 0
            self._pending_bytes = 0


class _CopyTranscodeSink:
    """psycopg2 COPY TO STDOUT -> 完整行切片 -> csv.reader 解析 -> 脱敏 -> _AtomicCsvPartWriter 流式写."""

    def __init__(
        self,
        *,
        part_writer: _AtomicCsvPartWriter,
        row_transformer: Optional[Callable[[Sequence[Any]], List[Any]]],
        row_limit: int,
        header_row_included: bool,
        cancel_token: CancelToken,
        on_progress: Optional[Callable[[int, int, int], None]] = None,
    ) -> None:
        self._pw = part_writer
        self._tf = row_transformer
        self._limit = max(0, int(row_limit or 0))
        self._expect_header = header_row_included
        self._cancel = cancel_token
        self._on_progress = on_progress
        self._buf = bytearray()
        self._in_quotes = False
        self.received_any = False
        self._pending_rows = 0
        self._pending_bytes = 0

    def _process_complete_bytes(self, chunk: bytes) -> None:
        text = chunk.decode("utf-8", errors="replace")
        reader = csv.reader(io.StringIO(text), delimiter=",", quotechar='"', doublequote=True)
        for row in reader:
            if self._cancel.abort_requested:
                raise JobAbortedError("任务已强行中止")
            if self._expect_header:
                self._expect_header = False
                self._pw.set_headers_if_empty(row)
                continue
            if self._limit > 0 and self._pw.total_rows >= self._limit:
                return
            norm_row: List[Any] = [None if cell == r"\N" else cell for cell in row]
            out_row = self._tf(norm_row) if self._tf is not None else norm_row
            db = self._pw.write_row(out_row)
            self._pending_rows += 1
            self._pending_bytes += db if db > 0 else 32
            if self._on_progress is not None and self._pending_rows >= 2000:
                self._on_progress(self._pending_rows, self._pending_bytes, 0)
                self._pending_rows = 0
                self._pending_bytes = 0

    def write(self, data: Any) -> int:
        if self._cancel.abort_requested:
            raise JobAbortedError("任务已强行中止")
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        if not raw:
            return 0
        self.received_any = True
        if not self._in_quotes and b'"' not in raw:
            old_len = len(self._buf)
            self._buf.extend(raw)
            if len(self._buf) >= 256 * 1024:
                nl = raw.rfind(b"\n")
                if nl >= 0:
                    cut = old_len + nl + 1
                    head = bytes(self._buf[:cut])
                    self._buf = bytearray(self._buf[cut:])
                    self._process_complete_bytes(head)
            return len(raw)

        start = 0
        for idx, b in enumerate(raw):
            if b == 34:
                self._in_quotes = not self._in_quotes
            elif b == 10 and not self._in_quotes:
                if len(self._buf) + (idx + 1 - start) >= 256 * 1024:
                    self._buf.extend(raw[start : idx + 1])
                    head = bytes(self._buf)
                    self._buf.clear()
                    self._process_complete_bytes(head)
                    start = idx + 1
        if start < len(raw):
            self._buf.extend(raw[start:])
        return len(raw)

    def flush(self) -> None:
        if self._buf:
            tail = bytes(self._buf)
            self._buf.clear()
            self._process_complete_bytes(tail)
        if self._on_progress is not None and (self._pending_rows > 0 or self._pending_bytes > 0):
            self._on_progress(self._pending_rows, self._pending_bytes, 0)
            self._pending_rows = 0
            self._pending_bytes = 0


def _wrap_sql_with_limit(sql: str, row_limit: int, dialect: str) -> str:
    lim = max(0, int(row_limit or 0))
    if lim <= 0:
        return sql
    dt = normalize_dialect(dialect)
    if dt in ("ORACLE", "DM8"):
        return f"SELECT * FROM ({sql}) _dog_lim WHERE ROWNUM <= {lim}"
    if dt == "DB2":
        return f"SELECT * FROM ({sql}) AS _dog_lim FETCH FIRST {lim} ROWS ONLY"
    return f"SELECT * FROM ({sql}) AS _dog_lim LIMIT {lim}"


def _run_dws_copy_zero_parse_export(
    ctx: Any,
    *,
    src_conn_id: str,
    src_dialect: str,
    select_sqls: Sequence[str],
    headers: Sequence[str],
    output_path: str,
    export_opts: Dict[str, Any],
    row_limit: int,
    cancel_token: CancelToken,
    on_progress: Optional[Callable[[int, int, int], None]] = None,
    on_file_committed: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """华为 DWS / PGSQL 内置零解析 COPY TO STDOUT 直写落盘通道."""
    opts = normalize_export_options(export_opts)
    final_path = _resolve_non_colliding_base(
        output_path,
        split_rows=0,
        overwrite_policy=opts["overwrite_policy"],
    )
    parent = os.path.dirname(os.path.abspath(final_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{final_path}.tmp.{os.getpid()}.{threading.get_ident()}"

    sql_proofs: List[str] = []
    raw_fh: Any = None
    gz_fh: Any = None
    hash_wrap: Optional[_HashingFileWrapper] = None
    wrote_any_copy_data = False

    try:
        with open_readonly_conn(ctx, src_conn_id, timeout_sec=300) as rconn:
            rhkey = cancel_token.register_handle(rconn, src_dialect)
            try:
                cur = rconn.cursor()
                try:
                    if not hasattr(cur, "copy_expert"):
                        raise CopyPipeUnsupportedError("当前驱动不支持 copy_expert")
                    _ensure_standard_conforming_strings(rconn, cur)

                    raw_fh = open(tmp_path, "wb", buffering=2 * 1024 * 1024)
                    hash_wrap = _HashingFileWrapper(raw_fh)
                    bin_sink: Any = hash_wrap
                    if opts["compression"] == "gzip":
                        gz_fh = gzip.GzipFile(filename="", mode="wb", fileobj=hash_wrap, compresslevel=5)
                        bin_sink = gz_fh

                    if opts["encoding"] == "utf-8-bom":
                        bin_sink.write(codecs.BOM_UTF8)

                    use_custom_header = bool(opts["include_header"] and headers)
                    if use_custom_header:
                        bin_sink.write(
                            _format_single_csv_header_bytes(
                                headers,
                                delimiter=opts["delimiter"],
                                quote_char=opts["quote_char"],
                                escape_char=opts["escape_char"],
                            )
                        )

                    q_byte = ord(opts["quote_char"][0]) if opts["quote_char"] else 34
                    total_rows = 0
                    for s_idx, raw_sql in enumerate(select_sqls):
                        if cancel_token.abort_requested:
                            raise JobAbortedError("任务已强行中止")
                        eff_sql = _wrap_sql_with_limit(raw_sql, row_limit, src_dialect) if (row_limit > 0 and len(select_sqls) == 1) else raw_sql
                        need_pg_header = bool(opts["include_header"] and (not use_custom_header) and s_idx == 0)
                        sink = _DirectCopyToFileSink(
                            bin_sink=bin_sink,
                            quote_byte=q_byte,
                            skip_first_line_count=need_pg_header,
                            cancel_token=cancel_token,
                            on_progress=on_progress,
                        )
                        variants = (
                            _build_pg_copy_out_sql(
                                eff_sql,
                                header=need_pg_header,
                                delimiter=opts["delimiter"],
                                null_token=opts["null_token"],
                                quote_char=opts["quote_char"],
                                escape_char=opts["escape_char"],
                                legacy=False,
                            ),
                            _build_pg_copy_out_sql(
                                eff_sql,
                                header=need_pg_header,
                                delimiter=opts["delimiter"],
                                null_token=opts["null_token"],
                                quote_char=opts["quote_char"],
                                escape_char=opts["escape_char"],
                                legacy=True,
                            ),
                        )
                        used_copy_sql = variants[0]
                        for v_idx, c_sql in enumerate(variants):
                            used_copy_sql = c_sql
                            try:
                                _copy_expert_buffered(cur, c_sql, sink)
                                break
                            except JobAbortedError:
                                raise
                            except Exception as exc:
                                if sink.raw_bytes == 0 and not wrote_any_copy_data:
                                    try:
                                        if hasattr(rconn, "rollback"):
                                            rconn.rollback()
                                        _ensure_standard_conforming_strings(rconn, cur)
                                    except Exception:
                                        pass
                                    if v_idx == 0 and _is_copy_syntax_error(exc):
                                        continue
                                    raise CopyPipeUnsupportedError(f"COPY TO STDOUT 不兼容，将回退游标导出: {exc}") from exc
                                _tag_exc(exc, stage="csv_export", sql=c_sql)
                                raise
                        sink.flush()
                        if sink.raw_bytes > 0:
                            wrote_any_copy_data = True
                        total_rows += sink.rows_written
                        sql_proofs.append(used_copy_sql)
                finally:
                    cur.close()
            finally:
                cancel_token.unregister_handle(rhkey)

        if gz_fh is not None:
            gz_fh.close()
            gz_fh = None
        assert hash_wrap is not None and raw_fh is not None
        hash_wrap.flush()
        os.fsync(raw_fh.fileno())
        total_bytes = hash_wrap.bytes_written
        digest = hash_wrap.hexdigest()
        hash_wrap.close()
        raw_fh.close()
        raw_fh = None

        os.replace(tmp_path, final_path)
        file_info = {
            "part_idx": 1,
            "file_path": final_path,
            "file_name": os.path.basename(final_path),
            "rows": total_rows,
            "bytes": total_bytes,
            "sha256": digest,
            "compression": opts["compression"],
            "encoding": opts["encoding"],
        }
        if on_file_committed is not None:
            on_file_committed(file_info)
        return {
            "rows_done": total_rows,
            "bytes_done": total_bytes,
            "exported_files": [file_info],
            "sql_proofs": sql_proofs,
            "route_mode": "dws_zero_parse_copy_out",
            "errors": [],
            "error_details": [],
        }
    except BaseException:
        for h in (gz_fh, raw_fh):
            if h is not None:
                try:
                    h.close()
                except Exception:
                    pass
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        raise


def _run_dws_copy_transcode_export(
    ctx: Any,
    *,
    src_conn_id: str,
    src_dialect: str,
    select_sqls: Sequence[str],
    headers: Sequence[str],
    output_path: str,
    export_opts: Dict[str, Any],
    row_transformer: Optional[Callable[[Sequence[Any]], List[Any]]],
    row_limit: int,
    cancel_token: CancelToken,
    on_progress: Optional[Callable[[int, int, int], None]] = None,
    on_file_committed: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """华为 DWS / PGSQL 内置 COPY TO STDOUT 拉流 + 转码/脱敏/分卷通道."""
    pw = _AtomicCsvPartWriter(
        base_output_path=output_path,
        headers=headers,
        export_opts=export_opts,
        on_file_committed=on_file_committed,
    )
    sql_proofs: List[str] = []
    received_any = False
    try:
        with open_readonly_conn(ctx, src_conn_id, timeout_sec=300) as rconn:
            rhkey = cancel_token.register_handle(rconn, src_dialect)
            try:
                cur = rconn.cursor()
                try:
                    if not hasattr(cur, "copy_expert"):
                        raise CopyPipeUnsupportedError("当前驱动不支持 copy_expert")
                    _ensure_standard_conforming_strings(rconn, cur)
                    for s_idx, raw_sql in enumerate(select_sqls):
                        if cancel_token.abort_requested:
                            raise JobAbortedError("任务已强行中止")
                        if row_limit > 0 and pw.total_rows >= row_limit:
                            break
                        eff_sql = _wrap_sql_with_limit(raw_sql, row_limit, src_dialect) if (row_limit > 0 and len(select_sqls) == 1) else raw_sql
                        need_hdr = (not headers) and s_idx == 0
                        sink = _CopyTranscodeSink(
                            part_writer=pw,
                            row_transformer=row_transformer,
                            row_limit=row_limit,
                            header_row_included=need_hdr,
                            cancel_token=cancel_token,
                            on_progress=on_progress,
                        )
                        hdr_opt = "true" if need_hdr else "false"
                        variants = (
                            f"COPY ({eff_sql}) TO STDOUT WITH (FORMAT csv, HEADER {hdr_opt}, NULL '\\N', ENCODING 'UTF8')",
                            f"COPY ({eff_sql}) TO STDOUT CSV {'HEADER ' if need_hdr else ''}NULL '\\N'",
                        )
                        used_sql = variants[0]
                        for v_idx, c_sql in enumerate(variants):
                            used_sql = c_sql
                            try:
                                _copy_expert_buffered(cur, c_sql, sink)
                                break
                            except JobAbortedError:
                                raise
                            except Exception as exc:
                                if not sink.received_any and not received_any:
                                    try:
                                        if hasattr(rconn, "rollback"):
                                            rconn.rollback()
                                        _ensure_standard_conforming_strings(rconn, cur)
                                    except Exception:
                                        pass
                                    if v_idx == 0 and _is_copy_syntax_error(exc):
                                        continue
                                    raise CopyPipeUnsupportedError(f"COPY TO STDOUT 不兼容，回退游标读取: {exc}") from exc
                                _tag_exc(exc, stage="csv_export", sql=c_sql)
                                raise
                        sink.flush()
                        if sink.received_any:
                            received_any = True
                        sql_proofs.append(used_sql)
                finally:
                    cur.close()
            finally:
                cancel_token.unregister_handle(rhkey)
        files = pw.finish()
        return {
            "rows_done": pw.total_rows,
            "bytes_done": pw.total_bytes,
            "exported_files": files,
            "sql_proofs": sql_proofs,
            "route_mode": "dws_transcode_copy_out",
            "errors": [],
            "error_details": [],
        }
    except BaseException:
        pw.abort()
        raise


def _iter_cursor_with_headers(
    src_adapter: BaseProtocolAdapter,
    raw_conn: Any,
    select_sql: str,
    batch_size: int,
    cancel_token: CancelToken,
    need_headers: bool,
) -> Tuple[List[str], Iterator[List[List[Any]]]]:
    """流式读取批次；当 need_headers=True（如自定义 SQL）时顺便探测结果集列名."""
    dt = normalize_dialect(src_adapter.dialect_name)
    if need_headers and dt == "INCEPTOR" and hasattr(raw_conn, "execute_query_with_meta"):
        cols_meta, raw_rows, _ = raw_conn.execute_query_with_meta(select_sql, max_rows=5_000_000)
        hdrs = [str(c.get("name") or c.get("column_name") or f"col_{i + 1}") for i, c in enumerate(cols_meta or [])]

        def _gen_inc() -> Iterator[List[List[Any]]]:
            bs = max(1000, int(batch_size or 10000))
            for i in range(0, len(raw_rows), bs):
                if cancel_token.abort_requested:
                    raise JobAbortedError("任务已强行中止")
                yield [list(r) for r in raw_rows[i : i + bs]]

        return hdrs, _gen_inc()

    if need_headers and hasattr(raw_conn, "cursor"):
        cur = raw_conn.cursor()
        cur.execute(select_sql)
        hdrs = [str(d[0] or f"col_{i + 1}") for i, d in enumerate(cur.description or [])]

        def _gen_cur() -> Iterator[List[List[Any]]]:
            bs = max(1000, int(batch_size or 10000))
            try:
                while True:
                    if cancel_token.abort_requested:
                        raise JobAbortedError("任务已强行中止")
                    rows = cur.fetchmany(bs)
                    if not rows:
                        break
                    yield [list(r) for r in rows]
            finally:
                cur.close()

        return hdrs, _gen_cur()

    return [], src_adapter.iter_read_batches(raw_conn, select_sql, batch_size, cancel_token)


def run_builtin_csv_export_table(
    ctx: Any,
    *,
    src_conn_id: str,
    src_adapter: BaseProtocolAdapter,
    select_sqls: Sequence[str],
    headers: Sequence[str],
    column_mappings: Sequence[Dict[str, Any]],
    output_path: str,
    export_opts: Dict[str, Any],
    row_transformer: Optional[Callable[[Sequence[Any]], List[Any]]],
    perf_cfg: Dict[str, Any],
    row_limit: int,
    cancel_token: CancelToken,
    on_progress: Optional[Callable[[int, int, int], None]] = None,
    on_file_committed: Optional[Callable[[Dict[str, Any]], None]] = None,
    secrets: Sequence[str] = (),
) -> Dict[str, Any]:
    """内置纯 Python 高速 CSV 导出执行器：DWS 优先走 psycopg2 COPY TO STDOUT，其余走流式分页批读."""
    src_prof = ctx.connection_hub.require_profile(src_conn_id)
    src_dialect = normalize_dialect(getattr(src_prof, "db_type", src_adapter.dialect_name))
    opts = normalize_export_options(export_opts)
    eff_sqls = [str(s).strip() for s in select_sqls if str(s or "").strip()]
    if not eff_sqls:
        raise ValueError("缺少有效的导出查询 SQL")

    # 1) DWS / PGSQL / Kingbase 优先走 psycopg2 copy_expert COPY TO STDOUT 高速路径
    if src_dialect in ("DWS", "PGSQL", "KINGBASE"):
        zp_ok, _ = can_use_dws_zero_parse_export(
            src_db_type=src_dialect,
            export_opts=opts,
            column_mappings=column_mappings,
        )
        try:
            if zp_ok and row_transformer is None:
                return _run_dws_copy_zero_parse_export(
                    ctx,
                    src_conn_id=src_conn_id,
                    src_dialect=src_dialect,
                    select_sqls=eff_sqls,
                    headers=headers,
                    output_path=output_path,
                    export_opts=opts,
                    row_limit=row_limit,
                    cancel_token=cancel_token,
                    on_progress=on_progress,
                    on_file_committed=on_file_committed,
                )
            return _run_dws_copy_transcode_export(
                ctx,
                src_conn_id=src_conn_id,
                src_dialect=src_dialect,
                select_sqls=eff_sqls,
                headers=headers,
                output_path=output_path,
                export_opts=opts,
                row_transformer=row_transformer,
                row_limit=row_limit,
                cancel_token=cancel_token,
                on_progress=on_progress,
                on_file_committed=on_file_committed,
            )
        except CopyPipeUnsupportedError:
            # 仅在未写出任何字节时平滑回退至下方通用游标流式导出
            pass
        except JobAbortedError:
            raise
        except Exception as exc:
            ed = extract_exception_diagnostics(
                exc,
                stage="csv_export",
                sql=str(getattr(exc, "_dm_failed_sql", "") or eff_sqls[0]),
                secrets=secrets,
            )
            return {
                "rows_done": 0,
                "bytes_done": 0,
                "exported_files": [],
                "sql_proofs": list(eff_sqls),
                "route_mode": "dws_zero_parse_copy_out" if zp_ok else "dws_transcode_copy_out",
                "errors": [ed["message"]],
                "error_details": [ed],
            }

    # 2) Inceptor / MySQL / Doris / Oracle / DM8 / DB2 / SQLite / 回退游标流式导出
    pw = _AtomicCsvPartWriter(
        base_output_path=output_path,
        headers=headers,
        export_opts=opts,
        on_file_committed=on_file_committed,
    )
    batch_size = max(2000, min(50000, int(perf_cfg.get("batch_size") or 20000)))
    sql_proofs: List[str] = []
    route_mode = (
        "inceptor_columnar_csv_export" if src_dialect == "INCEPTOR" else "builtin_streaming_csv_export"
    )
    try:
        with open_readonly_conn(ctx, src_conn_id, timeout_sec=300) as rconn:
            rhkey = cancel_token.register_handle(rconn, src_dialect)
            try:
                for raw_sql in eff_sqls:
                    if cancel_token.abort_requested:
                        raise JobAbortedError("任务已强行中止")
                    if row_limit > 0 and pw.total_rows >= row_limit:
                        break
                    eff_sql = (
                        _wrap_sql_with_limit(raw_sql, row_limit, src_dialect)
                        if (row_limit > 0 and len(eff_sqls) == 1)
                        else raw_sql
                    )
                    sql_proofs.append(eff_sql)
                    need_hdr = len(pw.headers) == 0
                    found_hdrs, batch_iter = _iter_cursor_with_headers(
                        src_adapter, rconn, eff_sql, batch_size, cancel_token, need_hdr
                    )
                    if found_hdrs:
                        pw.set_headers_if_empty(found_hdrs)
                    try:
                        for batch in batch_iter:
                            if cancel_token.abort_requested:
                                raise JobAbortedError("任务已强行中止")
                            b_rows = 0
                            b_bytes = 0
                            for row in batch:
                                if row_limit > 0 and pw.total_rows >= row_limit:
                                    break
                                out_r = row_transformer(row) if row_transformer is not None else row
                                db = pw.write_row(out_r)
                                b_rows += 1
                                b_bytes += db if db > 0 else max(16, len(out_r) * 12)
                            if on_progress is not None and b_rows > 0:
                                on_progress(b_rows, b_bytes, 0)
                            if row_limit > 0 and pw.total_rows >= row_limit:
                                break
                    finally:
                        if hasattr(batch_iter, "close"):
                            try:
                                batch_iter.close()
                            except Exception:
                                pass
            finally:
                cancel_token.unregister_handle(rhkey)

        files = pw.finish()
        return {
            "rows_done": pw.total_rows,
            "bytes_done": pw.total_bytes,
            "exported_files": files,
            "sql_proofs": sql_proofs,
            "route_mode": route_mode,
            "errors": [],
            "error_details": [],
        }
    except JobAbortedError:
        pw.abort()
        raise
    except Exception as exc:
        pw.abort()
        ed = extract_exception_diagnostics(
            exc,
            stage="csv_export",
            sql=str(getattr(exc, "_dm_failed_sql", "") or (sql_proofs[-1] if sql_proofs else eff_sqls[0])),
            secrets=secrets,
        )
        return {
            "rows_done": 0,
            "bytes_done": 0,
            "exported_files": [],
            "sql_proofs": sql_proofs or list(eff_sqls),
            "route_mode": route_mode,
            "errors": [ed["message"]],
            "error_details": [ed],
        }


# =========================================================================
# 8. 流式下载响应（单文件直传 / 多文件多卷自动打包 .zip，零内存膨胀）
# =========================================================================


def make_safe_content_disposition(filename: str) -> str:
    clean = str(filename or "export.csv").replace("\r", "").replace("\n", "").replace('"', "")
    ascii_fb = re.sub(r"[^a-zA-Z0-9._-]+", "_", clean).strip("._") or "export.csv"
    return f"attachment; filename={ascii_fb}; filename*=UTF-8''{_url_quote(clean)}"


def build_export_download_stream(
    internal_files: Sequence[Dict[str, Any]],
    *,
    part: Optional[int] = None,
    job_id: str = "export",
) -> Tuple[Iterator[bytes], str, str, Dict[str, str]]:
    """构造流式文件下载迭代器与响应头：单文件直出 CSV/Gzip，多文件/多分卷自动落盘打包 .zip 流式下发."""
    files = [dict(f) for f in (internal_files or []) if str(f.get("abs_path") or "").strip()]
    if not files:
        raise FileNotFoundError("未找到可下载的 CSV 导出产物")

    if part is not None:
        idx = int(part)
        if idx < 0 or idx >= len(files):
            raise FileNotFoundError(f"请求的导出分卷序号超出范围: {idx}")
        selected = [files[idx]]
    else:
        selected = files

    for item in selected:
        ap = str(item.get("abs_path") or "")
        if not ap or not os.path.isfile(ap):
            raise FileNotFoundError(f"导出文件已过期或被移除：{item.get('file_name') or 'export.csv'}")

    if len(selected) == 1:
        finfo = selected[0]
        abs_p = str(finfo["abs_path"])
        fname = str(finfo.get("file_name") or os.path.basename(abs_p) or "export.csv")
        is_gz = str(finfo.get("compression") or "").lower() == "gzip" or fname.lower().endswith(".gz")
        media_type = "application/gzip" if is_gz else "text/csv; charset=utf-8"
        file_sz = os.path.getsize(abs_p)

        def _iter_single() -> Iterator[bytes]:
            with open(abs_p, "rb") as fh:
                while True:
                    chunk = fh.read(256 * 1024)
                    if not chunk:
                        break
                    yield chunk

        headers = {
            "Content-Disposition": make_safe_content_disposition(fname),
            "Content-Length": str(file_sz),
            "X-Content-Type-Options": "nosniff",
        }
        return _iter_single(), media_type, fname, headers

    # 多表 / 多分卷：使用临时磁盘文件打包 zip 并流式返回，避免大文件占满内存，结束后立即清理临时 zip
    safe_jid = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(job_id or "csv_export")).strip("_") or "csv_export"
    zip_name = f"{safe_jid}_csv_export.zip"
    tmp_fd, tmp_zip_path = tempfile.mkstemp(prefix="dog_csv_dl_", suffix=".zip")
    os.close(tmp_fd)
    try:
        seen_arc: set[str] = set()
        with zipfile.ZipFile(tmp_zip_path, mode="w") as zf:
            for item in selected:
                ap = str(item["abs_path"])
                arc_name = str(item.get("file_name") or os.path.basename(ap) or "export.csv")
                base_arc = arc_name
                dup_i = 2
                while arc_name.lower() in seen_arc:
                    stem, ext = _split_csv_stem_ext(base_arc)
                    arc_name = f"{stem}_{dup_i}{ext}"
                    dup_i += 1
                seen_arc.add(arc_name.lower())
                comp_type = zipfile.ZIP_STORED if arc_name.lower().endswith(".gz") else zipfile.ZIP_DEFLATED
                zf.write(ap, arcname=arc_name, compress_type=comp_type)
        zip_sz = os.path.getsize(tmp_zip_path)
    except BaseException:
        try:
            os.remove(tmp_zip_path)
        except Exception:
            pass
        raise

    def _iter_zip() -> Iterator[bytes]:
        try:
            with open(tmp_zip_path, "rb") as fh:
                while True:
                    chunk = fh.read(256 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            try:
                os.remove(tmp_zip_path)
            except Exception:
                pass

    headers = {
        "Content-Disposition": make_safe_content_disposition(zip_name),
        "Content-Length": str(zip_sz),
        "X-Content-Type-Options": "nosniff",
    }
    return _iter_zip(), "application/zip", zip_name, headers
