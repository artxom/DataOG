"""Rust Sidecar 执行器探测、SHA-256 校验、JSONL IPC 通信桥接与无密码 CLI 清单导出 (sidecar_bridge.py)."""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import subprocess
from typing import Any, Callable, Dict, List, Optional

from .db_session import get_profile_summary
from .type_mapper import normalize_dialect

SETTING_SIDECAR_PATH = "rust_sidecar_path"
SETTING_SIDECAR_ENABLED = "rust_sidecar_enabled"
SETTING_MASK_SALT = "masking_global_salt"
SETTING_DEFAULT_ARCHIVE_DIR = "default_archive_dir"


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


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


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def probe_sidecar_status(store: Any) -> Dict[str, Any]:
    """探测本机已配置的独立 Rust Sidecar 二进制状态（不可用时静默回退至内置纯 Python 协议引擎）."""
    configured_path = get_setting(store, SETTING_SIDECAR_PATH, "").strip()
    enabled_raw = get_setting(store, SETTING_SIDECAR_ENABLED, "1").strip().lower()
    enabled = enabled_raw not in ("0", "false", "no", "off")
    mask_salt = get_setting(store, SETTING_MASK_SALT, "dataog-migrator")
    archive_dir = get_setting(store, SETTING_DEFAULT_ARCHIVE_DIR, "")

    status: Dict[str, Any] = {
        "configured_path": configured_path,
        "enabled": enabled,
        "available": False,
        "version": "",
        "sha256": "",
        "protocol_version": "1.0",
        "supported_dialects": ["DWS", "PGSQL", "MYSQL", "OCEANBASE", "TIDB", "DORIS", "STARROCKS", "SQLITE"],
        "builtin_dialects": ["DWS", "PGSQL", "MYSQL", "DORIS", "DM8", "ORACLE", "DB2", "INCEPTOR", "SQLITE", "CUSTOM_JDBC"],
        "note": "未配置独立 Rust Sidecar 二进制；当前自动由内置纯 Python 协议引擎提供开箱即用高速搬运。",
        "mask_salt_configured": bool(mask_salt),
        "default_archive_dir": archive_dir,
    }

    if not configured_path:
        return status
    if not os.path.isfile(configured_path):
        status["note"] = f"指定的 Rust Sidecar 文件不存在: {configured_path}（已自动回退内置通道）"
        return status
    if not os.access(configured_path, os.X_OK):
        status["note"] = f"指定的 Rust Sidecar 缺少可执行权限: {configured_path}"
        return status

    try:
        proc = subprocess.run(
            [configured_path, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        ver_text = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode == 0 and ver_text:
            status["version"] = ver_text.splitlines()[0][:80]
            status["sha256"] = _sha256_file(configured_path)
            status["available"] = bool(enabled)
            status["note"] = (
                f"Rust Sidecar 已就绪 ({status['version']})，PG/DWS/MySQL/Doris/SQLite 与 .dogarc 归档将自动走极速通道。"
                if enabled
                else f"已检测到 Rust Sidecar ({status['version']})，当前手动暂停，全部任务走内置通道。"
            )
        else:
            status["note"] = f"Sidecar 版本探测失败 (code={proc.returncode})，已回退内置通道"
    except Exception as exc:
        status["note"] = f"Sidecar 探测异常 ({exc})，已回退内置通道"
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
        save_setting(store, SETTING_SIDECAR_PATH, str(sidecar_path).strip())
    if enabled is not None:
        save_setting(store, SETTING_SIDECAR_ENABLED, "1" if enabled else "0")
    if mask_salt is not None and str(mask_salt).strip():
        save_setting(store, SETTING_MASK_SALT, str(mask_salt).strip())
    if default_archive_dir is not None:
        save_setting(store, SETTING_DEFAULT_ARCHIVE_DIR, str(default_archive_dir).strip())
    return probe_sidecar_status(store)


def run_sidecar_ipc_job(
    binary_path: str,
    envelope: Dict[str, Any],
    *,
    on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    cancel_check: Optional[Callable[[], str]] = None,
) -> Dict[str, Any]:
    """通过 stdin 一次性内存投递 JobEnvelope（严禁命令行暴露密码）并消费 stdout JSONL 遥测流."""
    proc = subprocess.Popen(
        [binary_path, "serve-ipc"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        bufsize=1,
    )
    assert proc.stdin is not None and proc.stdout is not None
    proc.stdin.write(json.dumps(envelope, ensure_ascii=False) + "\n")
    proc.stdin.flush()

    final_result: Dict[str, Any] = {}
    sent_cancel = ""
    try:
        for line in proc.stdout:
            if cancel_check is not None:
                mode = cancel_check()
                if mode and mode != sent_cancel:
                    sent_cancel = mode
                    try:
                        proc.stdin.write(json.dumps({"cmd": mode}) + "\n")
                        proc.stdin.flush()
                    except Exception:
                        pass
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
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        rc = proc.wait(timeout=15)
        err_txt = ""
        if proc.stderr is not None:
            try:
                err_txt = proc.stderr.read().strip()
            except Exception:
                pass
        if rc != 0 and not final_result:
            raise RuntimeError(f"Rust Sidecar 异常退出 (code={rc}): {err_txt[:300]}")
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
            "sqlite_path": getattr(prof, "sqlite_path", "") if dt == "SQLITE" else "",
            "user_env": f"DATAOG_{role}_USER",
            "password_env": f"DATAOG_{role}_PASSWORD",
        }

    plan_id = str(plan.get("plan_id") or "plan")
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
        "advanced": plan.get("advanced") or {},
        "source": _safe_endpoint(src_prof, "SRC"),
        "target": _safe_endpoint(tgt_prof, "TGT"),
        "tables": plan.get("tables") or [],
        "security_note": "本清单物理剔除了全部数据库密码，运行时通过环境变量注入凭据。",
    }

    var_flags = " ".join(f"--var {k}={v}" for k, v in (plan.get("variables") or {}).items())
    var_part = f" {var_flags}" if var_flags else ""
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
