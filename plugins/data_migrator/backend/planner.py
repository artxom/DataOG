"""智能分片规划器、五级自适应通道选择器与三档性能预设 (planner.py).

核心目标：
1. 彻底告别盲目 MOD(hash) 导致的源库 N 倍全表扫描；
2. 遵循「同实例内推 -> 自定义条件 -> 原生分区(支持超多分区均衡分组) -> Inceptor 物理分桶(TABLESAMPLE) -> DWS 物理 DN(xc_node_id) -> 物理块(SQLite rowid / PG ctid) -> 数值与日期时间分位数(+空值兜底) -> 单流顺序读扇出并发写」决策树；
3. 按源/目标库类型、是否启用脱敏与 Rust Sidecar 就绪态自动择优选择 Tier 0~4 通道。
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import unquote as _url_unquote

from .db_session import get_endpoint_fingerprint, open_readonly_conn
from .masking import has_active_coercion, has_active_masking, render_sql_variables
from .type_mapper import normalize_dialect, qualify_table, quote_ident

RUST_NATIVE_DIALECTS = frozenset({"DWS", "PGSQL", "KINGBASE", "INCEPTOR", "MYSQL", "OCEANBASE", "TIDB", "GBASE", "DORIS", "STARROCKS", "SQLITE"})

DWS_MAX_PARTITIONS = 10000
DWS_DIRECT_PARTITIONS_LIMIT = 64
INCEPTOR_MAX_PARTITIONS = 5000
INCEPTOR_DIRECT_PARTITIONS_LIMIT = 32
_HIVE_DEFAULT_PARTITION = "__HIVE_DEFAULT_PARTITION__"

_PREFERRED_TIME_COL_HINTS = (
    "biz_date",
    "data_date",
    "etl_dt",
    "etl_date",
    "stat_date",
    "tx_date",
    "tran_date",
    "trade_date",
    "acct_date",
    "busi_date",
    "dt",
    "pt",
    "create_time",
    "created_at",
    "update_time",
    "updated_at",
    "tx_time",
    "trans_time",
)

def _detect_host_total_ram_mb() -> int:
    """零第三方依赖探测本机物理总内存 (MB)，兼容 Windows / macOS / Linux，供极速模式自适应吃满内存缓存."""
    try:
        if os.name == "nt":
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                mb = int(stat.ullTotalPhys // (1024 * 1024))
                if mb >= 1024:
                    return mb
        if hasattr(os, "sysconf"):
            names = getattr(os, "sysconf_names", {})
            if "SC_PAGE_SIZE" in names and "SC_PHYS_PAGES" in names:
                ps = int(os.sysconf("SC_PAGE_SIZE"))
                pp = int(os.sysconf("SC_PHYS_PAGES"))
                if ps > 0 and pp > 0:
                    mb = (ps * pp) // (1024 * 1024)
                    if mb >= 1024:
                        return mb
        if os.uname().sysname == "Darwin":
            import subprocess

            out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], timeout=1.5)
            mb = int(out.decode("ascii", errors="ignore").strip()) // (1024 * 1024)
            if mb >= 1024:
                return mb
    except Exception:
        pass
    return 16384


def _default_turbo_memory_budget_mb(total_ram_mb: Optional[int] = None) -> int:
    """按本机物理内存 45%（512MB 步进对齐，下限 4096MB、上限 16384MB）动态计算极速模式内存缓存配额."""
    ram = int(total_ram_mb if total_ram_mb is not None else _detect_host_total_ram_mb())
    target = (int(ram * 0.45) // 512) * 512
    return max(4096, min(16384, target))


PERF_PRESETS: Dict[str, Dict[str, Any]] = {
    "gentle": {
        "id": "gentle",
        "name": "温和守护",
        "short_name": "温和",
        "tag": "生产源库默认",
        "reader_concurrency": 2,
        "writer_concurrency": 4,
        "table_concurrency": 1,
        "batch_size": 10000,
        "memory_budget_mb": 256,
        "chunk_bytes_mb": 4,
        "commit_bytes_mb": 32,
        "disk_spill_enabled": False,
        "disk_spill_limit_gb": 32,
        "drop_indexes": False,
        "lag_limit_ms": 2000,
        "shard_sleep_ms": 50,
        "null_fallback_shard": True,
        "desc": "低并发低扰动，适合生产源库",
    },
    "balanced": {
        "id": "balanced",
        "name": "均衡高速",
        "short_name": "均衡",
        "tag": "推荐",
        "reader_concurrency": 4,
        "writer_concurrency": 8,
        "table_concurrency": 2,
        "batch_size": 20000,
        "memory_budget_mb": 1024,
        "chunk_bytes_mb": 8,
        "commit_bytes_mb": 64,
        "disk_spill_enabled": False,
        "disk_spill_limit_gb": 32,
        "drop_indexes": True,
        "lag_limit_ms": 5000,
        "shard_sleep_ms": 0,
        "null_fallback_shard": True,
        "desc": "读写解耦并发，速度与负载平衡",
    },
    "turbo": {
        "id": "turbo",
        "name": "极速满血",
        "short_name": "极速",
        "tag": "极速模式",
        "reader_concurrency": 12,
        "writer_concurrency": 16,
        "table_concurrency": 4,
        "batch_size": 50000,
        "memory_budget_mb": _default_turbo_memory_budget_mb(),
        "chunk_bytes_mb": 16,
        "commit_bytes_mb": 128,
        "disk_spill_enabled": True,
        "disk_spill_limit_gb": 128,
        "drop_indexes": True,
        "lag_limit_ms": 0,
        "shard_sleep_ms": 0,
        "null_fallback_shard": True,
        "desc": "大内存缓冲 + 硬盘中转，适合大表搬运",
    },
}


def resolve_perf_config(preset_id: str, advanced: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    pid = str(preset_id or "balanced").lower()
    base = dict(PERF_PRESETS.get(pid, PERF_PRESETS["balanced"]))
    if pid == "turbo":
        base["memory_budget_mb"] = _default_turbo_memory_budget_mb()
    cpu_cnt = max(2, os.cpu_count() or 4)
    adv = advanced or {}
    if "reader_concurrency" in adv and adv["reader_concurrency"] is not None:
        base["reader_concurrency"] = max(1, min(32, int(adv["reader_concurrency"])))
    elif pid == "turbo":
        # 远程数据库/Inceptor Thrift I/O 为网络与远端集群受限，禁止在 4 核办公云桌面上把 12 路并发误砍成 4 路
        base["reader_concurrency"] = min(base["reader_concurrency"], max(12, cpu_cnt * 3))
    elif pid == "balanced":
        base["reader_concurrency"] = min(base["reader_concurrency"], max(4, cpu_cnt * 2))
    else:
        base["reader_concurrency"] = min(base["reader_concurrency"], max(2, cpu_cnt))
    if "writer_concurrency" in adv and adv["writer_concurrency"] is not None:
        base["writer_concurrency"] = max(1, min(32, int(adv["writer_concurrency"])))
    elif pid == "turbo":
        base["writer_concurrency"] = min(base["writer_concurrency"], max(16, cpu_cnt * 4))
    elif pid == "balanced":
        base["writer_concurrency"] = min(base["writer_concurrency"], max(8, cpu_cnt * 3))
    else:
        base["writer_concurrency"] = min(base["writer_concurrency"], max(4, cpu_cnt * 2))
    if "table_concurrency" in adv and adv["table_concurrency"] is not None:
        base["table_concurrency"] = max(1, min(8, int(adv["table_concurrency"])))
    else:
        base["table_concurrency"] = max(1, min(8, int(base.get("table_concurrency", 1))))
    if "batch_size" in adv and adv["batch_size"] is not None:
        base["batch_size"] = max(500, min(100000, int(adv["batch_size"])))
    if "memory_budget_mb" in adv and adv["memory_budget_mb"] is not None:
        base["memory_budget_mb"] = max(64, min(32768, int(adv["memory_budget_mb"])))
    if "chunk_bytes_mb" in adv and adv["chunk_bytes_mb"] is not None:
        base["chunk_bytes_mb"] = max(1, min(64, int(adv["chunk_bytes_mb"])))
    if "commit_bytes_mb" in adv and adv["commit_bytes_mb"] is not None:
        base["commit_bytes_mb"] = max(8, min(256, int(adv["commit_bytes_mb"])))
    if "disk_spill_limit_gb" in adv and adv["disk_spill_limit_gb"] is not None:
        base["disk_spill_limit_gb"] = max(1, min(512, int(adv["disk_spill_limit_gb"])))
    for bkey in ("drop_indexes", "null_fallback_shard", "disk_spill_enabled"):
        if bkey in adv and adv[bkey] is not None:
            base[bkey] = bool(adv[bkey])
    for ikey in ("lag_limit_ms", "shard_sleep_ms"):
        if ikey in adv and adv[ikey] is not None:
            base[ikey] = max(0, int(adv[ikey]))
    base["local_cpu_count"] = cpu_cnt
    return base


def _is_rust_capable_profile(profile: Any) -> bool:
    """确认连接档案可由 Rust Sidecar 原生线协议直连（严禁将 JDBC 轨道连接误路由至 Rust）."""
    if profile is None:
        return False
    track = str(getattr(profile, "driver_track", "NATIVE") or "NATIVE").strip().upper()
    if track == "JDBC":
        return False
    dt = normalize_dialect(getattr(profile, "db_type", ""))
    if dt not in RUST_NATIVE_DIALECTS:
        return False
    if dt == "SQLITE":
        return bool(str(getattr(profile, "sqlite_path", "") or getattr(profile, "dbname", "")).strip())
    return bool(str(getattr(profile, "host", "") or "").strip())


def select_adaptive_highway(
    *,
    job_mode: str,
    src_profile: Any,
    tgt_profile: Any,
    column_mappings: Sequence[Dict[str, Any]],
    rust_sidecar_ready: bool,
    archive_compression: str = "gzip",
    csv_zero_parse: bool = False,
    csv_zero_parse_blockers: Optional[Sequence[str]] = None,
    csv_export_options: Optional[Dict[str, Any]] = None,
    sidecar_status: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """根据两端指纹、方言家族、脱敏配置与 Rust Sidecar 就绪态自动择优决定数据通道."""
    mode = str(job_mode or "db2db").lower()
    src_dt = normalize_dialect(getattr(src_profile, "db_type", "")) if src_profile else ""
    tgt_dt = normalize_dialect(getattr(tgt_profile, "db_type", "")) if tgt_profile else ""
    src_rust_ok = _is_rust_capable_profile(src_profile)
    tgt_rust_ok = _is_rust_capable_profile(tgt_profile)
    masking_on = has_active_masking(column_mappings)
    coercion_on = has_active_coercion(column_mappings)
    row_transform_on = masking_on or coercion_on

    if mode == "csv_export":
        from .csv_export import analyze_csv_export_route

        eff_sc = sidecar_status if sidecar_status is not None else {"available": bool(rust_sidecar_ready), "version": "1.8.0" if rust_sidecar_ready else ""}
        return analyze_csv_export_route(
            src_profile=src_profile,
            export_opts=csv_export_options or {},
            column_mappings=column_mappings,
            sidecar_status=eff_sc,
        )

    if mode == "csv_import":
        zp_blockers = [str(b) for b in (csv_zero_parse_blockers or ()) if str(b).strip()]
        if rust_sidecar_ready and tgt_rust_ok:
            if tgt_dt in ("DWS", "PGSQL", "KINGBASE"):
                if csv_zero_parse and not masking_on:
                    return {
                        "tier": 1,
                        "engine": "rust_sidecar",
                        "route_mode": "dws_zero_parse_copy_in",
                        "highway": f"Tier 1 · Rust CSV 零解析并行 COPY ({tgt_dt})",
                        "zero_parse": True,
                        "reason": "满足零解析直通条件（UTF-8、全列顺序一致、无脱敏或派生列），原始字节直接并发写入 COPY FROM STDIN",
                        "blockers": [],
                    }
                return {
                    "tier": 1,
                    "engine": "rust_sidecar",
                    "route_mode": "dws_multicore_copy_in",
                    "highway": f"Tier 1 · Rust CSV 多核解析并行 COPY ({tgt_dt})",
                    "zero_parse": False,
                    "reason": "使用 Rust 多核流式解析与列投影/转码后并行灌入 COPY FROM STDIN（64-128 MB 大窗口提交）",
                    "blockers": zp_blockers,
                }
            if tgt_dt == "INCEPTOR":
                return {
                    "tier": 1,
                    "engine": "rust_sidecar",
                    "route_mode": "inceptor_vector_csv_in",
                    "highway": "Tier 1 · Rust CSV 多核解析 + 超向量并发写 (INCEPTOR)",
                    "zero_parse": False,
                    "reason": "Rust 多核流式解析并通过 Inceptor 超向量稀疏并发写入通道批量入库",
                    "blockers": [],
                }
            if tgt_dt in ("DORIS", "STARROCKS"):
                return {
                    "tier": 1,
                    "engine": "rust_sidecar",
                    "route_mode": "stream_load_csv_in",
                    "highway": f"Tier 1 · Rust CSV 并发 Stream Load ({tgt_dt})",
                    "zero_parse": False,
                    "reason": f"Rust 多核流式切片并经由 {tgt_dt} HTTP Stream Load 并发导入",
                    "blockers": [],
                }
            return {
                "tier": 2,
                "engine": "rust_sidecar",
                "route_mode": "rust_streaming_csv_in",
                "highway": f"Tier 2 · Rust CSV 并发导入 ({tgt_dt})",
                "zero_parse": False,
                "reason": f"Rust 多核流式解析并经由原生协议并发写入 {tgt_dt}",
                "blockers": [],
            }
        fb_blockers = list(zp_blockers)
        if not rust_sidecar_ready:
            fb_blockers.append("未启用 Rust Sidecar 引擎，自动使用内置高速通道")
        elif not tgt_rust_ok:
            fb_blockers.append(f"目标连接 ({tgt_dt}) 为 JDBC 或非原生线协议轨道")
        if tgt_dt in ("DWS", "PGSQL", "KINGBASE"):
            return {
                "tier": 3,
                "engine": "builtin",
                "route_mode": "builtin_pg_copy_in",
                "highway": f"Tier 3 · 内置多连接 COPY FROM STDIN ({tgt_dt})",
                "zero_parse": False,
                "reason": f"通过内置多连接 psycopg2 copy_expert 并发写入 {tgt_dt}",
                "blockers": fb_blockers,
            }
        if tgt_dt == "INCEPTOR":
            return {
                "tier": 3,
                "engine": "builtin",
                "route_mode": "builtin_inceptor_csv_in",
                "highway": "Tier 3 · 内置 Inceptor 多连接超向量导入",
                "zero_parse": False,
                "reason": "通过内置多连接 Inceptor 超向量批写通道并发入库",
                "blockers": fb_blockers,
            }
        if tgt_dt in ("DM8", "ORACLE", "DB2", "CUSTOM_JDBC"):
            return {
                "tier": 3,
                "engine": "builtin",
                "route_mode": "builtin_jdbc_csv_in",
                "highway": f"Tier 3 · 内置 JDBC Batch CSV 导入 ({tgt_dt})",
                "zero_parse": False,
                "reason": f"通过内置 JDBC Batch 并发批量写入 {tgt_dt}",
                "blockers": fb_blockers,
            }
        return {
            "tier": 3,
            "engine": "builtin",
            "route_mode": "builtin_batch_csv_in",
            "highway": f"Tier 3 · 内置 CSV 并发批量导入 ({tgt_dt})",
            "zero_parse": False,
            "reason": f"通过内置批量事务通道流式导入 {tgt_dt}",
            "blockers": fb_blockers,
        }

    if mode == "export":
        if rust_sidecar_ready and src_rust_ok:
            return {
                "tier": 1,
                "engine": "rust_sidecar",
                "route_mode": "rust_archive_export",
                "highway": f"Rust {archive_compression.upper()} 并发归档",
                "zero_parse": not masking_on,
                "reason": "Rust 多分片并行读取并直接压缩写入 .dogarc 归档包",
                "blockers": [],
            }
        return {
            "tier": 3,
            "engine": "builtin",
            "route_mode": "builtin_archive_export",
            "highway": f"内置 {archive_compression.upper()} 流式归档",
            "zero_parse": False,
            "reason": "内置流式分页读取并原子写入 .dogarc 归档包",
            "blockers": [],
        }

    if mode == "restore":
        if rust_sidecar_ready and tgt_rust_ok:
            return {
                "tier": 1,
                "engine": "rust_sidecar",
                "route_mode": "rust_archive_restore",
                "highway": f"Rust 归档直灌 ({tgt_dt})",
                "zero_parse": not masking_on,
                "reason": "Rust 多分片并行解压直灌目标库",
                "blockers": [],
            }
        return {
            "tier": 3,
            "engine": "builtin",
            "route_mode": "builtin_archive_restore",
            "highway": f"内置批量还原 ({tgt_dt})",
            "zero_parse": False,
            "reason": "内置分片解压并批量写入目标库",
            "blockers": [],
        }

    # db2db
    src_fp = get_endpoint_fingerprint(src_profile)
    tgt_fp = get_endpoint_fingerprint(tgt_profile)
    if src_fp and src_fp == tgt_fp and not row_transform_on:
        return {
            "tier": 0,
            "engine": "in_db_pushdown",
            "route_mode": "in_db_pushdown",
            "highway": "Tier 0 · 同实例库内直传 (0 网卡)",
            "zero_parse": True,
            "reason": "源目标同实例且无脱敏/转换，直接下推 INSERT INTO ... SELECT",
            "blockers": [],
        }

    if rust_sidecar_ready and src_rust_ok and tgt_rust_ok and not coercion_on:
        if tgt_dt in ("DORIS", "STARROCKS"):
            return {
                "tier": 2,
                "engine": "rust_sidecar",
                "route_mode": "rust_stream_load",
                "highway": "Tier 2 · Rust HTTP Stream Load 并发管道",
                "zero_parse": False,
                "reason": "Rust 读写解耦并经由 HTTP Stream Load 并发导入",
                "blockers": [],
            }
        if src_dt in ("DWS", "PGSQL", "KINGBASE") and tgt_dt in ("DWS", "PGSQL", "KINGBASE") and not row_transform_on:
            return {
                "tier": 1,
                "engine": "rust_sidecar",
                "route_mode": "rust_copy_zero_parse",
                "highway": "Tier 1 · Rust COPY 零解析直通",
                "zero_parse": True,
                "reason": "同协议族且无在线脱敏，原始 COPY 字节直通转发",
                "blockers": [],
            }
        if src_dt == "INCEPTOR" or tgt_dt == "INCEPTOR":
            return {
                "tier": 2,
                "engine": "rust_sidecar",
                "route_mode": "rust_inceptor_pipe",
                "highway": (
                    f"Tier 2 · Rust Inceptor 并发脱敏管道 ({src_dt}→{tgt_dt})"
                    if masking_on
                    else f"Tier 2 · Rust Inceptor 流式直通 ({src_dt}→{tgt_dt})"
                ),
                "zero_parse": False,
                "reason": "Rust HS2 列式读取与超向量稀疏并发写管道",
                "blockers": [],
            }
        return {
            "tier": 2,
            "engine": "rust_sidecar",
            "route_mode": "rust_heterogeneous_pipe",
            "highway": "Tier 2 · Rust 并发脱敏管道" if masking_on else "Tier 2 · Rust 异构原生管道",
            "zero_parse": False,
            "reason": "Rust 读写解耦原生二进制协议流式搬运",
            "blockers": [],
        }

    # 内置纯 Python 协议高速通道
    if src_dt in ("DWS", "PGSQL", "KINGBASE") and tgt_dt in ("DWS", "PGSQL", "KINGBASE"):
        return {
            "tier": 3,
            "engine": "builtin",
            "route_mode": "builtin_pg_copy_pipe",
            "highway": "Tier 3 · 内置 psycopg2 COPY 流直通" if not row_transform_on else "Tier 3 · 内置 COPY + 脱敏/值兼容管道",
            "zero_parse": not row_transform_on,
            "reason": "内置 psycopg2 COPY TO STDOUT / FROM STDIN 流式通道",
            "blockers": [],
        }
    if tgt_dt in ("DORIS", "STARROCKS"):
        return {
            "tier": 3,
            "engine": "builtin",
            "route_mode": "builtin_stream_load",
            "highway": "Tier 3 · 内置 HTTP Stream Load",
            "zero_parse": False,
            "reason": "内置分批 HTTP Stream Load 通道",
            "blockers": [],
        }
    if src_dt in ("DM8", "ORACLE", "DB2", "CUSTOM_JDBC") or tgt_dt in ("DM8", "ORACLE", "DB2", "CUSTOM_JDBC"):
        return {
            "tier": 3,
            "engine": "builtin",
            "route_mode": "builtin_jdbc_batch",
            "highway": "Tier 3 · 内置 JDBC Batch 流式通道",
            "zero_parse": False,
            "reason": "内置 JDBC 批量读写通道",
            "blockers": [],
        }
    if src_dt == "INCEPTOR" or tgt_dt == "INCEPTOR":
        return {
            "tier": 3,
            "engine": "builtin",
            "route_mode": "builtin_inceptor_batch",
            "highway": "Tier 3 · 内置 Inceptor 分区批量通道",
            "zero_parse": False,
            "reason": "内置 Inceptor 分页读取与批量写入通道",
            "blockers": [],
        }
    return {
        "tier": 3,
        "engine": "builtin",
        "route_mode": "builtin_generic_batch",
        "highway": f"Tier 3 · 内置协议批量通道 ({src_dt}→{tgt_dt})",
        "zero_parse": False,
        "reason": f"内置流式分批搬运 ({src_dt}→{tgt_dt})",
        "blockers": [],
    }


def _is_numeric_type(dtype: str) -> bool:
    low = str(dtype or "").lower()
    return any(tok in low for tok in ("int", "serial", "number", "numeric", "decimal")) and "varchar" not in low


def _is_time_type(dtype: str) -> bool:
    low = str(dtype or "").lower()
    return any(tok in low for tok in ("date", "time")) and "varchar" not in low and "char" not in low


def _is_string_type(dtype: str) -> bool:
    low = str(dtype or "").lower()
    return any(tok in low for tok in ("char", "text", "string", "clob"))


def _combine_predicates(base_where: str, shard_pred: str) -> str:
    b = str(base_where or "").strip()
    s = str(shard_pred or "").strip()
    if b and s:
        return f"({b}) AND ({s})"
    return b or s


def _sql_escape_literal(val: str, dt: str) -> str:
    s = str(val)
    if dt in ("INCEPTOR", "MYSQL", "OCEANBASE", "TIDB", "GBASE", "DORIS", "STARROCKS"):
        return "'" + s.replace("\\", "\\\\").replace("'", "\\'") + "'"
    return "'" + s.replace("'", "''") + "'"


def _parse_pg_array_text(raw_text: str) -> List[str]:
    """解析 PostgreSQL/DWS `histogram_bounds::text`（支持带引号时间戳、转义引号与裸数值）."""
    s = str(raw_text or "").strip()
    if s.startswith("{") and s.endswith("}"):
        s = s[1:-1]
    if not s:
        return []
    out: List[str] = []
    buf: List[str] = []
    in_quotes = False
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if in_quotes:
            if ch == "\\" and i + 1 < n:
                buf.append(s[i + 1])
                i += 2
                continue
            if ch == '"':
                if i + 1 < n and s[i + 1] == '"':
                    buf.append('"')
                    i += 2
                    continue
                in_quotes = False
                i += 1
                continue
            buf.append(ch)
            i += 1
        else:
            if ch == '"':
                in_quotes = True
                i += 1
            elif ch == ",":
                tok = "".join(buf).strip()
                if tok and tok.upper() != "NULL":
                    out.append(tok)
                buf = []
                i += 1
            else:
                buf.append(ch)
                i += 1
    tail = "".join(buf).strip()
    if tail and tail.upper() != "NULL":
        out.append(tail)
    return out


def _parse_temporal_value(val: Any) -> Tuple[Optional[datetime.datetime], str]:
    """解析 DATE/TIMESTAMP/CHAR(8) 日期值并返回 (datetime, format_kind)."""
    if isinstance(val, datetime.datetime):
        return val.replace(tzinfo=None), "datetime"
    if isinstance(val, datetime.date):
        return datetime.datetime(val.year, val.month, val.day), "date"
    s = str(val or "").strip()
    if not s:
        return None, ""
    if re.fullmatch(r"\d{8}", s):
        try:
            return datetime.datetime.strptime(s, "%Y%m%d"), "ymd8"
        except ValueError:
            return None, ""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        try:
            return datetime.datetime.strptime(s, "%Y-%m-%d"), "date"
        except ValueError:
            return None, ""
    if re.fullmatch(r"\d{4}/\d{2}/\d{2}", s):
        try:
            return datetime.datetime.strptime(s, "%Y/%m/%d"), "slash_date"
        except ValueError:
            return None, ""
    clean = s.replace("T", " ").split("+")[0].split(".")[0].strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y%m%d%H%M%S"):
        try:
            return datetime.datetime.strptime(clean, fmt), "datetime"
        except ValueError:
            continue
    return None, ""


def _format_temporal_value(dt_val: datetime.datetime, kind: str) -> str:
    if kind == "ymd8":
        return dt_val.strftime("%Y%m%d")
    if kind == "date":
        return dt_val.strftime("%Y-%m-%d")
    if kind == "slash_date":
        return dt_val.strftime("%Y/%m/%d")
    return dt_val.strftime("%Y-%m-%d %H:%M:%S")


def _interpolate_temporal_cuts(lo_raw: Any, hi_raw: Any, target_n: int) -> List[str]:
    """根据最小/最大时间值生成严格递增的半开区间切点（支持 DATE/TIMESTAMP/CHAR(8)）."""
    lo_dt, kind_lo = _parse_temporal_value(lo_raw)
    hi_dt, kind_hi = _parse_temporal_value(hi_raw)
    if lo_dt is None or hi_dt is None or hi_dt <= lo_dt or target_n <= 1:
        return []
    kind = kind_lo or kind_hi or "date"
    total_sec = (hi_dt - lo_dt).total_seconds()
    if total_sec <= 0:
        return []
    cuts: List[str] = []
    seen: set[str] = set()
    lo_str = _format_temporal_value(lo_dt, kind)
    hi_str = _format_temporal_value(hi_dt, kind)
    for i in range(1, target_n):
        offset_sec = total_sec * i / target_n
        cur_dt = lo_dt + datetime.timedelta(seconds=offset_sec)
        if kind in ("ymd8", "date", "slash_date"):
            cur_dt = datetime.datetime(cur_dt.year, cur_dt.month, cur_dt.day)
        else:
            cur_dt = cur_dt.replace(microsecond=0)
        s = _format_temporal_value(cur_dt, kind)
        if s > lo_str and s <= hi_str and s not in seen:
            seen.add(s)
            cuts.append(s)
    cuts.sort()
    return cuts


def _exec_ro_rows(
    conn: Any,
    dt: str,
    sql: str,
    params: Optional[Tuple[Any, ...]] = None,
    *,
    max_rows: int = 5000,
) -> List[List[Any]]:
    """统一只读查询辅助：兼容 InceptorThriftClient (execute_query) 与标准 DB-API (cursor)."""
    if dt == "INCEPTOR" or not hasattr(conn, "cursor"):
        if hasattr(conn, "execute_query"):
            rows = conn.execute_query(sql, max_rows=max_rows) or []
            return [list(r) for r in rows]
        return []
    cur = conn.cursor()
    try:
        if params is not None:
            cur.execute(sql, params)
        else:
            cur.execute(sql)
        if hasattr(cur, "fetchall"):
            rows = cur.fetchall() or []
            return [list(r) for r in rows]
        one = cur.fetchone() if hasattr(cur, "fetchone") else None
        return [list(one)] if one is not None else []
    finally:
        cur.close()


def _pack_dws_partition_groups(
    part_entries: Sequence[Tuple[str, int]],
    group_count: int,
) -> List[List[str]]:
    """按分区估算行数 LPT 贪心均衡分组，确保每个分区恰好归属 1 组（零遗漏、零重叠、防大分区长尾）."""
    n = len(part_entries)
    g = max(1, min(int(group_count), n))
    has_weights = any(w > 0 for _, w in part_entries)
    if not has_weights:
        groups: List[List[str]] = [[] for _ in range(g)]
        for idx, (pname, _) in enumerate(part_entries):
            groups[(idx * g) // n].append(pname)
        return [grp for grp in groups if grp]

    sorted_items = sorted(part_entries, key=lambda x: (-x[1], x[0]))
    bins: List[Tuple[int, List[str]]] = [(0, []) for _ in range(g)]
    for pname, weight in sorted_items:
        best_i = min(range(g), key=lambda idx: (bins[idx][0], len(bins[idx][1])))
        cur_w, cur_list = bins[best_i]
        cur_list.append(pname)
        bins[best_i] = (cur_w + max(1, weight), cur_list)
    return [grp for _, grp in bins if grp]


def _has_top_level_or(sql: str) -> bool:
    """判断 WHERE 条件中是否存在顶层 OR（括号深度 0 且不在单引号字符串内）."""
    depth = 0
    in_quote = False
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if in_quote:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    i += 2
                    continue
                in_quote = False
            i += 1
            continue
        if ch == "'":
            in_quote = True
            i += 1
            continue
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0 and (ch == "o" or ch == "O") and i + 1 < n and sql[i + 1] in ("r", "R"):
            prev_ok = i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == "_")
            next_ok = i + 2 >= n or not (sql[i + 2].isalnum() or sql[i + 2] == "_")
            if prev_ok and next_ok:
                return True
        i += 1
    return False


def _split_top_level_and(sql: str) -> List[str]:
    """按顶层 AND 拆分 WHERE 谓词，自动剥离整句外层冗余括号."""
    s = str(sql or "").strip()
    while s.startswith("(") and s.endswith(")"):
        depth = 0
        in_q = False
        wraps_all = True
        for idx, ch in enumerate(s):
            if in_q:
                if ch == "'" and (idx == 0 or s[idx - 1] != "\\"):
                    in_q = False
                continue
            if ch == "'":
                in_q = True
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx < len(s) - 1:
                    wraps_all = False
                    break
        if wraps_all and depth == 0:
            s = s[1:-1].strip()
        else:
            break
    parts: List[str] = []
    depth = 0
    in_q = False
    start = 0
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if in_q:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "'":
                if i + 1 < n and s[i + 1] == "'":
                    i += 2
                    continue
                in_q = False
            i += 1
            continue
        if ch == "'":
            in_q = True
            i += 1
            continue
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0 and s[i : i + 3].upper() == "AND":
            prev_ok = i == 0 or not (s[i - 1].isalnum() or s[i - 1] == "_")
            next_ok = i + 3 >= n or not (s[i + 3].isalnum() or s[i + 3] == "_")
            # 跳过 BETWEEN ... AND ... 中的 AND（先屏蔽单引号字面量再计数，避免误吞后续顶层 AND）
            clean_prefix = re.sub(r"'(?:''|[^'])*'", "''", s[start:i]).upper()
            pending_between = len(re.findall(r"\bBETWEEN\b", clean_prefix)) > len(
                re.findall(r"\bAND\b", clean_prefix)
            )
            if prev_ok and next_ok and not pending_between:
                seg = s[start:i].strip()
                if seg:
                    parts.append(seg)
                start = i + 3
                i += 3
                continue
        i += 1
    tail = s[start:].strip()
    if tail:
        parts.append(tail)
    return parts


_INCEPTOR_INT_TYPES = frozenset({"tinyint", "smallint", "int", "integer", "bigint", "int1", "int2", "int4", "int8"})
_WHERE_VAL_ATOM_RE = re.compile(
    r"""^(?:
        '([^']*)'
        |(-?\d+)
        |DATE\s*'([^']*)'
        |TO_DATE\s*\(\s*'([^']*)'\s*\)
        |CAST\s*\(\s*'([^']*)'\s+AS\s+(?:DATE|TIMESTAMP|STRING|(?:VARCHAR|CHAR)(?:\s*\(\s*\d+\s*\))?)\s*\)
    )$""",
    re.IGNORECASE | re.VERBOSE,
)


def _normalize_ymd_date_str(val: str) -> Optional[str]:
    s = str(val or "").strip()
    m1 = re.fullmatch(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})", s)
    if m1:
        yr, mo, dy = int(m1.group(1)), int(m1.group(2)), int(m1.group(3))
        if 1 <= mo <= 12 and 1 <= dy <= 31:
            return f"{yr:04d}-{mo:02d}-{dy:02d}"
    m2 = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", s)
    if m2:
        yr, mo, dy = int(m2.group(1)), int(m2.group(2)), int(m2.group(3))
        if 1 <= mo <= 12 and 1 <= dy <= 31:
            return f"{yr:04d}-{mo:02d}-{dy:02d}"
    return None


def _format_inceptor_part_pred_literal(raw_val: str, raw_col_type: str = "") -> str:
    """按分区键真实类型生成零隐式类型提升的谓词字面量，防止 INT='20251231' 触发 UDFToDouble 全表扫或 DATE 失配."""
    s = str(raw_val if raw_val is not None else "")
    base_t = str(raw_col_type or "").strip().lower().split("(", 1)[0].strip()
    if base_t in _INCEPTOR_INT_TYPES and re.fullmatch(r"-?\d+", s.strip()):
        return s.strip()
    if base_t == "date":
        norm_d = _normalize_ymd_date_str(s)
        if norm_d:
            return f"CAST('{norm_d}' AS DATE)"
    return _sql_escape_literal(s, "INCEPTOR")


def _extract_where_atom_val(expr: str) -> Optional[str]:
    """提取 WHERE 子句中的常量值（兼容 'val'、整数、DATE 'val'、TO_DATE('val')、CAST('val' AS DATE|STRING|VARCHAR)）."""
    e = str(expr or "").strip()
    while len(e) >= 2 and e[0] == "(" and e[-1] == ")":
        e = e[1:-1].strip()
    m = _WHERE_VAL_ATOM_RE.match(e)
    if not m:
        return None
    for idx in range(1, 6):
        g = m.group(idx)
        if g is not None:
            return g
    return None


def _same_comparable_format(a: str, b: str) -> bool:
    """确认两个分区字符串属于相同可字典序比较的日期/定长编码格式（防止 '9' > '10' 误剪枝）."""
    if len(a) != len(b):
        return False
    return bool(
        (re.fullmatch(r"\d{4}-\d{2}-\d{2}", a) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", b))
        or (re.fullmatch(r"\d{8}", a) and re.fullmatch(r"\d{8}", b))
        or (re.fullmatch(r"\d{6}", a) and re.fullmatch(r"\d{6}", b))
        or (re.fullmatch(r"\d{4}-\d{2}", a) and re.fullmatch(r"\d{4}-\d{2}", b))
    )


def _prune_inceptor_partitions_by_where(
    inc_parts: Sequence[Dict[str, Any]],
    rendered_base: str,
) -> Optional[List[Dict[str, Any]]]:
    """当用户 WHERE 已明确限定单分区列（=/IN/BETWEEN/范围，含 CAST/DATE/TO_DATE）且无顶层 OR 时，精准剪枝无关历史分区."""
    base = str(rendered_base or "").strip()
    if not base or not inc_parts or _has_top_level_or(base):
        return None
    col_names = {str(p.get("single_col") or "").strip().lower() for p in inc_parts if p.get("single_col")}
    if len(col_names) != 1 or not all(str(p.get("single_col") or "").strip() for p in inc_parts):
        return None
    pcol = next(iter(col_names))
    col_pat = rf"(?:[`\"]?[a-zA-Z_][a-zA-Z0-9_$]*[`\"]?\.)?[`\"]?{re.escape(pcol)}[`\"]?"

    allowed_eq: Optional[set[str]] = None
    lower_bounds: List[Tuple[str, bool]] = []  # (val, inclusive)
    upper_bounds: List[Tuple[str, bool]] = []  # (val, inclusive)
    matched_any = False

    for clause in _split_top_level_and(base):
        c = clause.strip()
        if c.startswith("(") and c.endswith(")"):
            c = c[1:-1].strip()
        # 1) col = <atom>
        m_eq = re.match(rf"^{col_pat}\s*=\s*(.+)$", c, flags=re.IGNORECASE)
        if m_eq:
            v = _extract_where_atom_val(m_eq.group(1))
            if v is not None:
                allowed_eq = {v} if allowed_eq is None else (allowed_eq & {v})
                matched_any = True
                continue
        # 2) col IN (<atom>, ...)
        m_in = re.match(rf"^{col_pat}\s+IN\s*\((.+)\)$", c, flags=re.IGNORECASE)
        if m_in:
            raw_items = [x.strip() for x in _split_top_level_csv_simple(m_in.group(1)) if x.strip()]
            vals: set[str] = set()
            ok_in = bool(raw_items)
            for it in raw_items:
                av = _extract_where_atom_val(it)
                if av is not None:
                    vals.add(av)
                else:
                    ok_in = False
                    break
            if ok_in:
                allowed_eq = vals if allowed_eq is None else (allowed_eq & vals)
                matched_any = True
                continue
        # 3) col BETWEEN <atom1> AND <atom2>
        m_bt = re.match(rf"^{col_pat}\s+BETWEEN\s+(.+?)\s+AND\s+(.+)$", c, flags=re.IGNORECASE)
        if m_bt:
            lo = _extract_where_atom_val(m_bt.group(1))
            hi = _extract_where_atom_val(m_bt.group(2))
            if lo is not None and hi is not None:
                lower_bounds.append((lo, True))
                upper_bounds.append((hi, True))
                matched_any = True
                continue
        # 4) col >= / > / <= / < <atom>
        m_cmp = re.match(rf"^{col_pat}\s*(>=|>|<=|<)\s*(.+)$", c, flags=re.IGNORECASE)
        if m_cmp:
            op = m_cmp.group(1)
            val = _extract_where_atom_val(m_cmp.group(2))
            if val is not None:
                if op in (">=", ">"):
                    lower_bounds.append((val, op == ">="))
                else:
                    upper_bounds.append((val, op == "<="))
                matched_any = True
                continue

    if not matched_any:
        return None

    kept: List[Dict[str, Any]] = []
    for p in inc_parts:
        sv = p.get("single_val")
        if sv is None:
            # 明确的 = / IN / BETWEEN / 范围过滤不会命中 __HIVE_DEFAULT_PARTITION__
            continue
        sv_s = str(sv)
        if allowed_eq is not None and sv_s not in allowed_eq:
            continue
        ok_rng = True
        for bval, inc in lower_bounds:
            if not _same_comparable_format(sv_s, bval):
                return None
            if (sv_s < bval) if inc else (sv_s <= bval):
                ok_rng = False
                break
        if not ok_rng:
            continue
        for bval, inc in upper_bounds:
            if not _same_comparable_format(sv_s, bval):
                return None
            if (sv_s > bval) if inc else (sv_s >= bval):
                ok_rng = False
                break
        if ok_rng:
            kept.append(p)
    return kept


def _pack_inceptor_partition_groups(
    part_preds: Sequence[Dict[str, Any]],
    group_count: int,
) -> List[Dict[str, str]]:
    """将大量星环 Inceptor 分区合并为均衡分片组，单分区列自动生成简洁 IN (...) 谓词（含默认分区紧凑合并）."""
    n = len(part_preds)
    g = max(1, min(int(group_count), n))
    buckets: List[List[Dict[str, Any]]] = [[] for _ in range(g)]
    for idx, item in enumerate(part_preds):
        buckets[(idx * g) // n].append(item)

    out: List[Dict[str, str]] = []
    for bidx, items in enumerate(buckets):
        if not items:
            continue
        single_cols = {
            str(it.get("single_col") or "")
            for it in items
            if it.get("single_col")
        }
        all_same_single_col = len(single_cols) == 1 and all(bool(it.get("single_col")) for it in items)
        if all_same_single_col:
            col_name = next(iter(single_cols))
            col_type = str(items[0].get("single_col_type") or "")
            normal_items = [it for it in items if it.get("single_val") is not None]
            special_items = [it for it in items if it.get("single_val") is None]
            parts_or: List[str] = []
            if normal_items:
                if len(normal_items) == 1:
                    parts_or.append(
                        f"{quote_ident(col_name, 'INCEPTOR')} = {_format_inceptor_part_pred_literal(str(normal_items[0]['single_val']), col_type)}"
                    )
                else:
                    vals_sql = ", ".join(
                        _format_inceptor_part_pred_literal(str(it["single_val"]), col_type) for it in normal_items
                    )
                    parts_or.append(f"{quote_ident(col_name, 'INCEPTOR')} IN ({vals_sql})")
            for sp in special_items:
                parts_or.append(f"({sp['predicate']})")
            pred = parts_or[0] if len(parts_or) == 1 else " OR ".join(f"({p})" for p in parts_or)
        else:
            pred = " OR ".join(f"({it['predicate']})" for it in items)
        first_lbl = str(items[0].get("label") or "")
        last_lbl = str(items[-1].get("label") or "")
        lbl = (
            f"分区组 #{bidx + 1} ({len(items)} 分区: {first_lbl}..{last_lbl})"
            if len(items) > 1
            else f"分区 {first_lbl}"
        )
        out.append({"label": lbl, "predicate": pred})
    return out


def _choose_bucket_divisor(num_buckets: int, target_n: int) -> int:
    """为 Inceptor/Hive 分桶表选择整除总桶数的 TABLESAMPLE(BUCKET i OUT OF d) 分母 d（零重扫、零漏桶）."""
    nb = int(num_buckets)
    if nb < 2:
        return 1
    cap = min(nb, 64)
    divisors = [d for d in range(2, cap + 1) if nb % d == 0]
    if not divisors:
        # 质数桶数且 <= 64 时直接按桶数全并行；过大质数桶不强切以防越界
        return nb if nb <= 64 else 1
    # 优先选 >= target_n 且 <= target_n * 2 的最小约数，否则选最接近 target_n 的约数
    goal = max(2, int(target_n))
    ge_cands = [d for d in divisors if goal <= d <= goal * 2]
    if ge_cands:
        return min(ge_cands)
    return min(divisors, key=lambda d: (abs(d - goal), -d))


def _split_top_level_csv_simple(text: str) -> List[str]:
    """按圆括号与单引号外的顶层逗号切分参数列表."""
    items: List[str] = []
    cur: List[str] = []
    depth = 0
    in_sq = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_sq:
            cur.append(ch)
            if ch == "\\" and i + 1 < n:
                cur.append(text[i + 1])
                i += 2
                continue
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    cur.append("'")
                    i += 2
                    continue
                in_sq = False
            i += 1
            continue
        if ch == "'":
            in_sq = True
            cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            cur.append(ch)
        elif ch == "," and depth == 0:
            items.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    tail = "".join(cur).strip()
    if tail:
        items.append(tail)
    return items


def _find_matching_paren_sql(text: str, open_idx: int) -> int:
    if open_idx < 0 or open_idx >= len(text) or text[open_idx] != "(":
        return -1
    depth = 0
    in_sq = False
    i = open_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if in_sq:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                in_sq = False
            i += 1
            continue
        if ch == "'":
            in_sq = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _parse_inceptor_describe_formatted_with_types(
    rows: Sequence[Sequence[Any]],
) -> Tuple[int, int, Dict[str, str]]:
    """从 Inceptor `DESCRIBE FORMATTED` 输出同时提取 (num_buckets, estimated_rows, col_types_lower)."""
    num_buckets = 0
    est_rows = 0
    col_types: Dict[str, str] = {}
    in_detail = False
    for r in rows:
        cells = [str(c).strip() if c is not None else "" for c in r]
        if not any(cells):
            continue
        c0 = cells[0]
        k0 = c0.lower().rstrip(":").strip()
        k1 = cells[1].lower().rstrip(":").strip() if len(cells) > 1 else ""
        v1 = cells[1] if len(cells) > 1 else ""
        v2 = cells[2] if len(cells) > 2 else ""
        if c0.startswith("#"):
            low_h = c0.lower()
            if "detailed table" in low_h or "storage info" in low_h:
                in_detail = True
            elif "col_name" in low_h or "partition" in low_h:
                in_detail = False
            continue
        if not in_detail and c0 and v1 and not c0.endswith(":"):
            clean_c = c0.strip("`\" ")
            if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", clean_c):
                col_types.setdefault(clean_c.lower(), v1)
        if k0 in ("num buckets", "num_buckets") and v1:
            try:
                val = int(v1)
                if val >= 2:
                    num_buckets = val
            except ValueError:
                pass
        elif k1 in ("num buckets", "num_buckets") and v2:
            try:
                val = int(v2)
                if val >= 2:
                    num_buckets = val
            except ValueError:
                pass
        elif k0 == "numrows" and v1:
            try:
                est_rows = max(est_rows, int(v1))
            except ValueError:
                pass
        elif k1 == "numrows" and v2:
            try:
                est_rows = max(est_rows, int(v2))
            except ValueError:
                pass
    return num_buckets, est_rows, col_types


def _parse_inceptor_describe_formatted(rows: Sequence[Sequence[Any]]) -> Tuple[int, int]:
    """从 Inceptor `DESCRIBE FORMATTED` 输出提取 (num_buckets, estimated_rows)."""
    nb, est, _ = _parse_inceptor_describe_formatted_with_types(rows)
    return nb, est


def _parse_inceptor_buckets_from_ddl(ddl_text: str) -> int:
    """从 `SHOW CREATE TABLE` DDL 兜底提取 CLUSTERED BY ... INTO N BUCKETS 分桶数（忽略引号字面量与行/块注释）."""
    txt = str(ddl_text or "")
    if not txt:
        return 0
    # 剥离单/双引号字符串与行/块注释，防止列 COMMENT 中含 'INTO 8 BUCKETS' 或 /* ... */ 误命中
    cleaned_parts: List[str] = []
    i = 0
    n = len(txt)
    while i < n:
        ch = txt[i]
        if ch in ("'", '"'):
            quote = ch
            cleaned_parts.append(" ")
            i += 1
            while i < n:
                if txt[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if txt[i] == quote:
                    if i + 1 < n and txt[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
        elif ch == "-" and i + 1 < n and txt[i + 1] == "-":
            while i < n and txt[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and txt[i + 1] == "*":
            cleaned_parts.append(" ")
            i += 2
            while i + 1 < n and not (txt[i] == "*" and txt[i + 1] == "/"):
                i += 1
            i = i + 2 if i + 1 < n else n
        else:
            cleaned_parts.append(ch)
            i += 1
    scrubbed = "".join(cleaned_parts)
    m = re.search(r"\bCLUSTERED\s+BY\b[\s\S]*?\bINTO\s+(\d+)\s+BUCKETS\b", scrubbed, re.IGNORECASE)
    if not m:
        return 0
    try:
        val = int(m.group(1))
        return val if val >= 2 else 0
    except ValueError:
        return 0


def _parse_inceptor_range_or_list_ddl(
    ddl_text: str,
    col_types_low: Dict[str, str],
) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
    """零扫表解析星环 Inceptor / ArgoDB `SHOW CREATE TABLE` 中的单键 RANGE / LIST 分区定义."""
    txt = str(ddl_text or "").strip()
    if not txt or re.search(r"\bSUBPARTITIONED\s+BY\b|\bSUBPARTITION\s+", txt, re.IGNORECASE):
        return None, None
    m_part = re.search(r"\bPARTITIONED\s+BY\s+(RANGE|LIST)\s*\(", txt, re.IGNORECASE)
    if not m_part:
        return None, None
    p_kind = m_part.group(1).upper()
    k_open = m_part.end() - 1
    k_close = _find_matching_paren_sql(txt, k_open)
    if k_close == -1:
        return None, None
    key_segs = _split_top_level_csv_simple(txt[k_open + 1 : k_close])
    if len(key_segs) != 1:
        return None, None
    key_tokens = key_segs[0].strip().split(None, 1)
    if not key_tokens:
        return None, None
    pk_name = key_tokens[0].strip("`\" ")
    if not pk_name or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", pk_name):
        return None, None
    inline_type = key_tokens[1].strip().split()[0] if len(key_tokens) > 1 else ""
    eff_type = inline_type or col_types_low.get(pk_name.lower(), "")
    base_t = eff_type.lower().split("(", 1)[0].strip()

    after_keys = txt[k_close + 1 :]
    m_defs = re.match(r"\s*\(", after_keys)
    if m_defs:
        d_open = m_defs.end() - 1
        d_close = _find_matching_paren_sql(after_keys, d_open)
        defs_block = after_keys[d_open + 1 : d_close] if d_close != -1 else after_keys[d_open + 1 :]
    else:
        defs_block = after_keys

    if p_kind == "RANGE":
        bounds_map: Dict[Any, Tuple[str, str, str]] = {}
        for pm in re.finditer(
            r"\bPARTITION\s+(?:`([^`]+)`|\"([^\"]+)\"|([A-Za-z0-9_$]+))\s+VALUES\s+LESS\s+THAN\s*\(",
            defs_block,
            re.IGNORECASE,
        ):
            pname = (pm.group(1) or pm.group(2) or pm.group(3) or "").strip()
            v_open = pm.end() - 1
            v_close = _find_matching_paren_sql(defs_block, v_open)
            if not pname or v_close == -1:
                continue
            b_inner = defs_block[v_open + 1 : v_close].strip()
            if not b_inner or b_inner.upper() == "MAXVALUE":
                continue
            b_parts = _split_top_level_csv_simple(b_inner)
            if len(b_parts) != 1:
                return None, None
            atom_v = _extract_where_atom_val(b_parts[0])
            if atom_v is None:
                return None, None
            if base_t in _INCEPTOR_INT_TYPES:
                if not re.fullmatch(r"-?\d+", atom_v.strip()):
                    return None, None
                sort_k: Any = (0, int(atom_v.strip()))
            elif base_t == "date":
                nd = _normalize_ymd_date_str(atom_v)
                if not nd:
                    return None, None
                atom_v = nd
                sort_k = (1, nd)
            else:
                sort_k = (2, atom_v)
            lit_sql = _format_inceptor_part_pred_literal(atom_v, eff_type)
            bounds_map.setdefault(sort_k, (atom_v, lit_sql, pname))
        if bounds_map:
            ordered = [bounds_map[k] for k in sorted(bounds_map.keys())]
            return {"col": pk_name, "col_type": eff_type, "bounds": ordered}, None
        return None, None

    # LIST
    list_items: List[Dict[str, Any]] = []
    seen_lits: List[str] = []
    seen_set: set[str] = set()
    for pm in re.finditer(
        r"\bPARTITION\s+(?:`([^`]+)`|\"([^\"]+)\"|([A-Za-z0-9_$]+))\s+VALUES\s+(?:IN\s*)?\(",
        defs_block,
        re.IGNORECASE,
    ):
        pname = (pm.group(1) or pm.group(2) or pm.group(3) or "").strip()
        v_open = pm.end() - 1
        v_close = _find_matching_paren_sql(defs_block, v_open)
        if not pname or v_close == -1:
            continue
        raw_tokens = _split_top_level_csv_simple(defs_block[v_open + 1 : v_close])
        item_lits: List[str] = []
        is_default = False
        for rt in raw_tokens:
            if rt.upper() == "DEFAULT":
                is_default = True
                continue
            av = _extract_where_atom_val(rt)
            if av is None:
                return None, None
            lit = _format_inceptor_part_pred_literal(av, eff_type)
            if lit not in seen_set:
                seen_set.add(lit)
                seen_lits.append(lit)
                item_lits.append(lit)
        if item_lits and not is_default:
            list_items.append({"name": pname, "lits": item_lits})
    if len(list_items) >= 2 and len(seen_lits) <= 500:
        return None, {"col": pk_name, "col_type": eff_type, "items": list_items, "all_lits": seen_lits}
    return None, None


def probe_source_table_stats(
    ctx: Any,
    connection_id: str,
    schema_name: str,
    table_name: str,
    base_where: str = "",
    columns: Sequence[Dict[str, Any]] = (),
) -> Dict[str, Any]:
    """轻量探测源表行数估算、DWS 分区/物理 DN 分布、Inceptor 单值/范围/列表分区或分桶、PG/SQLite 物理块特征（绝不触发全表扫崩溃）."""
    prof = ctx.connection_hub.require_profile(connection_id)
    dt = normalize_dialect(getattr(prof, "db_type", ""))
    fq = qualify_table(schema_name, table_name, dt)
    stats: Dict[str, Any] = {
        "estimated_rows": 0,
        "has_rowid": False,
        "rowid_min": None,
        "rowid_max": None,
        "partitions": [],
        "dws_partition_entries": [],
        "dws_locator_type": "",
        "dws_dn_node_ids": [],
        "inceptor_partitions": [],
        "inceptor_range_info": None,
        "inceptor_list_info": None,
        "inceptor_num_buckets": 0,
        "relpages": 0,
        "relkind": "r",
        "is_cstore": False,
    }
    col_types_low: Dict[str, str] = {}
    for cm in columns or ():
        cn = str(cm.get("column_name") or cm.get("source_column") or "").strip().strip("`\"")
        ct = str(cm.get("data_type") or cm.get("source_type") or "").strip()
        if cn and ct:
            col_types_low.setdefault(cn.lower(), ct)
    try:
        with open_readonly_conn(ctx, connection_id, timeout_sec=12) as conn:
            if dt == "INCEPTOR":
                if hasattr(conn, "execute_query"):
                    # 先轻量读取 DESCRIBE FORMATTED 获取分桶数、统计行数与分区键真实数据类型（DATE / INT / STRING）
                    # 放宽至 max_rows=2000，确保数百列超宽表也能完整读到底部的 Detailed Table / Storage Information
                    desc_rows_count = 0
                    try:
                        drows = conn.execute_query(f"DESCRIBE FORMATTED {fq}", max_rows=2000) or []
                        desc_rows_count = len(drows)
                        nb, est_r, desc_types = _parse_inceptor_describe_formatted_with_types(drows)
                        if nb >= 2:
                            stats["inceptor_num_buckets"] = nb
                        if est_r > stats["estimated_rows"]:
                            stats["estimated_rows"] = est_r
                        for k_low, t_val in desc_types.items():
                            col_types_low.setdefault(k_low, t_val)
                    except Exception:
                        pass

                    try:
                        prows = conn.execute_query(f"SHOW PARTITIONS {fq}", max_rows=INCEPTOR_MAX_PARTITIONS + 1) or []
                        if 2 <= len(prows) <= INCEPTOR_MAX_PARTITIONS:
                            part_preds: List[Dict[str, Any]] = []
                            expected_key_sig: Optional[Tuple[str, ...]] = None
                            valid = True
                            for r in prows:
                                spec = str(r[0] if r else "").strip()
                                if not spec or "=" not in spec:
                                    valid = False
                                    break
                                segs = spec.split("/")
                                clauses: List[str] = []
                                row_keys: List[str] = []
                                single_col = ""
                                single_col_type = ""
                                single_val: Optional[str] = None
                                for seg in segs:
                                    if "=" not in seg:
                                        valid = False
                                        break
                                    pk, pv = seg.split("=", 1)
                                    pk = pk.strip().strip("`\"")
                                    pv = pv.strip()
                                    if not pk or not re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_$]*", pk):
                                        valid = False
                                        break
                                    # 剥离部分 Inceptor 版本 SHOW PARTITIONS 外层单/双引号并解码 Hive URL 转义 (%3A/%20 等)
                                    if len(pv) >= 2 and ((pv[0] == "'" and pv[-1] == "'") or (pv[0] == '"' and pv[-1] == '"')):
                                        pv = pv[1:-1]
                                    if pv != _HIVE_DEFAULT_PARTITION and "%" in pv:
                                        pv = _url_unquote(pv)
                                    pk_low = pk.lower()
                                    pk_type = col_types_low.get(pk_low, "")
                                    row_keys.append(pk_low)
                                    q_pk = quote_ident(pk, "INCEPTOR")
                                    if pv == _HIVE_DEFAULT_PARTITION:
                                        clauses.append(
                                            f"({q_pk} IS NULL OR CAST({q_pk} AS STRING) = '' OR CAST({q_pk} AS STRING) = '{_HIVE_DEFAULT_PARTITION}')"
                                        )
                                        if len(segs) == 1:
                                            single_col = pk
                                            single_col_type = pk_type
                                            single_val = None
                                    else:
                                        clauses.append(f"{q_pk} = {_format_inceptor_part_pred_literal(pv, pk_type)}")
                                        if len(segs) == 1:
                                            single_col = pk
                                            single_col_type = pk_type
                                            single_val = pv
                                # 真实 Hive/Inceptor 单值分区每行分区键签名完全一致；范围分区若输出 `p_202601 = 2026-02-01` 则键名各异，自动拒绝！
                                key_sig = tuple(row_keys)
                                if expected_key_sig is None:
                                    expected_key_sig = key_sig
                                elif key_sig != expected_key_sig:
                                    valid = False
                                    break
                                if not valid or not clauses:
                                    valid = False
                                    break
                                part_preds.append(
                                    {
                                        "label": spec,
                                        "predicate": " AND ".join(clauses),
                                        "single_col": single_col,
                                        "single_col_type": single_col_type,
                                        "single_val": single_val,
                                    }
                                )
                            if valid and len(part_preds) >= 2:
                                stats["inceptor_partitions"] = part_preds
                    except Exception:
                        pass

                    # 若非单值分区（如星环 ArgoDB Holodesk / Stargate RANGE 或 LIST 分区表，或宽表分桶未命中），
                    # 零扫表读取 SHOW CREATE TABLE 提取 RANGE/LIST 分区与 CLUSTERED BY ... INTO N BUCKETS 兜底
                    need_ddl_probe = (not stats["inceptor_partitions"]) or (
                        stats["inceptor_num_buckets"] < 2 and desc_rows_count >= 2000
                    )
                    if need_ddl_probe:
                        try:
                            crows = conn.execute_query(f"SHOW CREATE TABLE {fq}", max_rows=2000) or []
                            ddl_lines = [str(r[0]) for r in crows if r and r[0] is not None]
                            if ddl_lines:
                                ddl_full = "\n".join(ddl_lines)
                                if not stats["inceptor_partitions"]:
                                    rng_info, lst_info = _parse_inceptor_range_or_list_ddl(ddl_full, col_types_low)
                                    if rng_info:
                                        stats["inceptor_range_info"] = rng_info
                                    elif lst_info:
                                        stats["inceptor_list_info"] = lst_info
                                if stats["inceptor_num_buckets"] < 2:
                                    ddl_nb = _parse_inceptor_buckets_from_ddl(ddl_full)
                                    if ddl_nb >= 2:
                                        stats["inceptor_num_buckets"] = ddl_nb
                        except Exception:
                            pass
                return stats

            cur = conn.cursor()
            try:
                if dt == "SQLITE":
                    where_clause = f" WHERE {base_where}" if base_where else ""
                    cur.execute(f"SELECT COUNT(*) FROM {fq}{where_clause}")
                    row = cur.fetchone()
                    stats["estimated_rows"] = int(row[0] or 0) if row else 0
                    try:
                        cur.execute(f"SELECT MIN(rowid), MAX(rowid) FROM {fq}{where_clause}")
                        r2 = cur.fetchone()
                        if r2 and r2[0] is not None and r2[1] is not None:
                            stats["has_rowid"] = True
                            stats["rowid_min"] = int(r2[0])
                            stats["rowid_max"] = int(r2[1])
                    except Exception:
                        pass
                elif dt in ("PGSQL", "DWS", "KINGBASE"):
                    try:
                        cur.execute("SET LOCAL statement_timeout = 3000")
                    except Exception:
                        pass
                    cur.execute(
                        """
                        SELECT
                            GREATEST(0, COALESCE(c.reltuples, 0))::bigint,
                            GREATEST(0, COALESCE(c.relpages, 0))::bigint,
                            COALESCE(c.relkind::text, 'r'),
                            COALESCE(array_to_string(c.reloptions, ','), '')
                        FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = %s AND c.relname = %s
                        """,
                        (schema_name or "public", table_name),
                    )
                    row = cur.fetchone()
                    if row and row[0] is not None:
                        stats["estimated_rows"] = int(row[0])
                        if len(row) >= 2 and row[1] is not None:
                            try:
                                stats["relpages"] = max(0, int(row[1]))
                            except (TypeError, ValueError):
                                pass
                        if len(row) >= 3 and row[2] is not None:
                            stats["relkind"] = str(row[2]).strip()
                        if len(row) >= 4 and row[3] is not None:
                            opt_low = str(row[3]).lower()
                            stats["is_cstore"] = any(tok in opt_low for tok in ("orientation=column", "orientation = column", "orc"))
                    # 华为 DWS：1) 轻量探测原生分区表清单（上限放宽至 10000，支持超多分区自动均衡分组）
                    if dt == "DWS":
                        try:
                            cur.execute(
                                f"""
                                SELECT p.relname, GREATEST(0, COALESCE(p.reltuples, 0))::bigint
                                FROM pg_partition p
                                JOIN pg_class c ON p.parentid = c.oid
                                JOIN pg_namespace n ON c.relnamespace = n.oid
                                WHERE n.nspname = %s AND c.relname = %s AND c.relkind = 'r' AND p.parttype = 'p'
                                ORDER BY p.oid
                                LIMIT {DWS_MAX_PARTITIONS + 1}
                                """,
                                (schema_name or "public", table_name),
                            )
                            prows = cur.fetchall() or []
                            # 严禁静默截断分区导致漏数：仅完整返回 <= DWS_MAX_PARTITIONS 个分区时采纳
                            if 1 <= len(prows) <= DWS_MAX_PARTITIONS:
                                entries: List[Tuple[str, int]] = []
                                for r in prows:
                                    if not r:
                                        continue
                                    pn = str(r[0] or "").strip()
                                    if not pn:
                                        continue
                                    pr = max(0, int(r[1] or 0)) if (len(r) > 1 and r[1] is not None) else 0
                                    entries.append((pn, pr))
                                part_rows_sum = sum(pr for _, pr in entries)
                                if part_rows_sum > stats["estimated_rows"]:
                                    stats["estimated_rows"] = part_rows_sum
                                if len(entries) >= 2:
                                    stats["partitions"] = [pn for pn, _ in entries]
                                    stats["dws_partition_entries"] = entries
                        except Exception:
                            try:
                                if hasattr(conn, "rollback"):
                                    conn.rollback()
                                cur.execute("SET LOCAL statement_timeout = 3000")
                            except Exception:
                                pass
                            stats["partitions"] = []
                            stats["dws_partition_entries"] = []

                        # 华为 DWS：2) 轻量探测表分布类型与物理 DN 清单（仅非复制表 H/N/G/L/M 允许按 xc_node_id 并行切片）
                        try:
                            xc_row = None
                            try:
                                cur.execute(
                                    """
                                    SELECT xc.pclocatortype::text, COALESCE(g.group_members::text, '')
                                    FROM pgxc_class xc
                                    JOIN pg_class c ON xc.pcrelid = c.oid
                                    JOIN pg_namespace n ON c.relnamespace = n.oid
                                    LEFT JOIN pgxc_group g ON g.group_name = xc.pgroup
                                    WHERE n.nspname = %s AND c.relname = %s AND c.relkind = 'r'
                                    LIMIT 1
                                    """,
                                    (schema_name or "public", table_name),
                                )
                                xc_row = cur.fetchone()
                            except Exception:
                                if hasattr(conn, "rollback"):
                                    conn.rollback()
                                try:
                                    cur.execute("SET LOCAL statement_timeout = 3000")
                                except Exception:
                                    pass
                                cur.execute(
                                    """
                                    SELECT xc.pclocatortype::text, ''
                                    FROM pgxc_class xc
                                    JOIN pg_class c ON xc.pcrelid = c.oid
                                    JOIN pg_namespace n ON c.relnamespace = n.oid
                                    WHERE n.nspname = %s AND c.relname = %s AND c.relkind = 'r'
                                    LIMIT 1
                                    """,
                                    (schema_name or "public", table_name),
                                )
                                xc_row = cur.fetchone()
                            loc_type = (
                                xc_row[0].strip().upper()
                                if (xc_row and isinstance(xc_row[0], str) and len(xc_row[0].strip()) == 1)
                                else ""
                            )
                            if loc_type in ("H", "N", "G", "L", "M"):
                                stats["dws_locator_type"] = loc_type
                                member_oids: set[int] = set()
                                if len(xc_row) >= 2 and isinstance(xc_row[1], str):
                                    for tok in xc_row[1].strip().strip("{}").replace(",", " ").split():
                                        if tok.isdigit():
                                            member_oids.add(int(tok))
                                cur.execute(
                                    "SELECT oid, node_id FROM pgxc_node WHERE node_type = 'D' ORDER BY node_id"
                                )
                                nrows = cur.fetchall() or []
                                matched_ids: List[int] = []
                                all_dn_ids: List[int] = []
                                for nr in nrows:
                                    if not nr or len(nr) < 2:
                                        continue
                                    oid_v, nid_v = nr[0], nr[1]
                                    if isinstance(nid_v, bool) or isinstance(oid_v, bool):
                                        continue
                                    try:
                                        nid_i = int(nid_v)
                                        oid_i = int(oid_v)
                                    except (TypeError, ValueError):
                                        continue
                                    all_dn_ids.append(nid_i)
                                    if member_oids and oid_i in member_oids:
                                        matched_ids.append(nid_i)
                                chosen_ids = sorted(set(matched_ids if len(matched_ids) >= 2 else all_dn_ids))
                                if len(chosen_ids) >= 2:
                                    stats["dws_dn_node_ids"] = chosen_ids
                        except Exception:
                            try:
                                if hasattr(conn, "rollback"):
                                    conn.rollback()
                            except Exception:
                                pass
                            stats["dws_dn_node_ids"] = []
                elif dt in ("MYSQL", "OCEANBASE", "TIDB", "DORIS", "STARROCKS", "GBASE"):
                    cur.execute(
                        "SELECT COALESCE(TABLE_ROWS, 0) FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
                        (schema_name or getattr(prof, "dbname", ""), table_name),
                    )
                    row = cur.fetchone()
                    if row and row[0] is not None:
                        stats["estimated_rows"] = int(row[0])
            finally:
                cur.close()
    except Exception:
        pass
    return stats


def _find_column_meta(columns: Sequence[Dict[str, Any]], col_name: str) -> Optional[Dict[str, Any]]:
    low = str(col_name or "").strip().lower()
    if not low:
        return None
    for c in columns:
        cn = str(c.get("column_name") or c.get("source_column") or "").strip()
        if cn.lower() == low:
            return c
    return None


def _auto_pick_time_column(columns: Sequence[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """按常见业务日期/时间戳命名优先级挑选自动范围切片候选列."""
    time_cols: List[Tuple[int, Dict[str, Any]]] = []
    for c in columns:
        cn = str(c.get("column_name") or c.get("source_column") or "").strip()
        ct = str(c.get("data_type") or c.get("source_type") or "")
        if not cn:
            continue
        low_n = cn.lower()
        if _is_time_type(ct):
            prio = 100
            for idx, hint in enumerate(_PREFERRED_TIME_COL_HINTS):
                if low_n == hint or low_n.endswith("_" + hint):
                    prio = idx
                    break
            time_cols.append((prio, c))
        elif _is_string_type(ct):
            for idx, hint in enumerate(_PREFERRED_TIME_COL_HINTS[:12]):
                if low_n == hint or low_n.endswith("_" + hint):
                    time_cols.append((50 + idx, c))
                    break
    if not time_cols:
        return None
    time_cols.sort(key=lambda x: x[0])
    return time_cols[0][1]


def _build_hash_mod_shards(
    *,
    dt: str,
    col_name: str,
    target_n: int,
    rendered_base: str,
    null_fallback: bool,
) -> List[Dict[str, Any]]:
    """构造显式哈希取模并行切片（仅当用户主动选择 hash_mod 策略时启用，含 NULL 兜底片防漏数）."""
    q_col = quote_ident(col_name, dt)
    k = max(2, min(64, int(target_n)))
    shards: List[Dict[str, Any]] = []
    for i in range(k):
        if dt == "INCEPTOR":
            expr = f"PMOD(HASH(CAST({q_col} AS STRING)), {k}) = {i}"
        elif dt in ("DWS", "PGSQL", "KINGBASE"):
            expr = f"MOD(ABS(HASHTEXT(CAST({q_col} AS TEXT))), {k}) = {i}"
        elif dt in ("MYSQL", "OCEANBASE", "TIDB", "GBASE", "DORIS", "STARROCKS"):
            expr = f"MOD(CRC32(CAST({q_col} AS CHAR)), {k}) = {i}"
        elif dt in ("ORACLE", "DM8"):
            expr = f"MOD(ORA_HASH({q_col}), {k}) = {i}"
        else:
            expr = f"ABS({q_col}) % {k} = {i}"
        pred = f"{q_col} IS NOT NULL AND {expr}"
        shards.append(
            {
                "shard_idx": len(shards),
                "label": f"Hash({col_name}) #{i + 1}/{k}",
                "predicate_sql": _combine_predicates(rendered_base, pred),
            }
        )
    if null_fallback:
        shards.append(
            {
                "shard_idx": len(shards),
                "label": f"{col_name} NULL 兜底",
                "predicate_sql": _combine_predicates(rendered_base, f"{q_col} IS NULL"),
            }
        )
    return shards


def plan_table_shards(
    ctx: Any,
    *,
    src_conn_id: str,
    schema_name: str,
    table_name: str,
    columns: Sequence[Dict[str, Any]],
    highway: Dict[str, Any],
    perf_cfg: Dict[str, Any],
    shard_strategy: str = "auto",
    shard_column: str = "",
    requested_shards: int = 0,
    base_where: str = "",
    custom_predicates: Optional[Sequence[str]] = None,
    variables: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """生成零重叠分片清单，确保自动模式下绝不退化为 N 倍全表扫描."""
    strategy = str(shard_strategy or "auto").strip().lower()
    rendered_base = render_sql_variables(base_where, variables)
    clean_custom = [render_sql_variables(p, variables).strip() for p in (custom_predicates or []) if str(p or "").strip()]

    if strategy == "single_stream":
        w_cnt = int(perf_cfg.get("writer_concurrency") or 4)
        return {
            "strategy_used": "single_stream_fanout",
            "strategy_label": f"单流顺序读 + 本机 {w_cnt} 路扇出写",
            "estimated_rows": 0,
            "shards": [{"shard_idx": 0, "label": "顺序流(本机扇出)", "predicate_sql": rendered_base}],
        }

    if strategy == "custom" and clean_custom:
        shards = [
            {
                "shard_idx": idx,
                "label": f"自定义切片 #{idx + 1}",
                "predicate_sql": _combine_predicates(rendered_base, pred),
            }
            for idx, pred in enumerate(clean_custom)
        ]
        return {
            "strategy_used": "custom",
            "strategy_label": f"自定义条件 ({len(shards)} 片)",
            "estimated_rows": 0,
            "shards": shards,
        }

    if highway.get("engine") == "in_db_pushdown":
        est_push = (
            int(probe_source_table_stats(ctx, src_conn_id, schema_name, table_name, rendered_base).get("estimated_rows") or 0)
            if src_conn_id
            else 0
        )
        return {
            "strategy_used": "in_db_pushdown",
            "strategy_label": "同实例服务端直传",
            "estimated_rows": est_push,
            "shards": [
                {
                    "shard_idx": 0,
                    "label": "服务端直传",
                    "predicate_sql": rendered_base,
                }
            ],
        }

    prof = ctx.connection_hub.require_profile(src_conn_id) if src_conn_id else None
    dt = normalize_dialect(getattr(prof, "db_type", "")) if prof else "SQLITE"
    stats = (
        probe_source_table_stats(ctx, src_conn_id, schema_name, table_name, rendered_base, columns=columns)
        if src_conn_id
        else {"estimated_rows": 0, "has_rowid": False}
    )
    est_rows = int(stats.get("estimated_rows") or 0)
    target_n = max(1, min(64, int(requested_shards or perf_cfg.get("reader_concurrency") or 4)))
    null_fallback = bool(perf_cfg.get("null_fallback_shard", True))
    explicit_col = str(shard_column or "").strip()

    # 小表（< 5000 行）在自动模式且未显式指定分片列时直接单流直通，避免切片开销
    if 0 < est_rows < 5000 and strategy == "auto" and requested_shards <= 1 and not explicit_col:
        return {
            "strategy_used": "single_stream",
            "strategy_label": "单流顺序直通",
            "estimated_rows": est_rows,
            "shards": [{"shard_idx": 0, "label": "全表顺序流", "predicate_sql": rendered_base}],
        }

    # 1.5 华为 DWS 原生分区表并行切片（<=64 逐分区，65..10000 按估算行数均衡打包分组，零截断零重复扫描）
    dws_part_entries: List[Tuple[str, int]] = list(stats.get("dws_partition_entries") or [])
    if not dws_part_entries and stats.get("partitions"):
        dws_part_entries = [(str(p).strip(), 0) for p in stats["partitions"] if str(p or "").strip()]
    if dt == "DWS" and len(dws_part_entries) >= 2 and strategy in ("auto", "partition") and not explicit_col:
        if len(dws_part_entries) <= DWS_DIRECT_PARTITIONS_LIMIT:
            shards = [
                {
                    "shard_idx": idx,
                    "label": f"分区 {part_name}",
                    "partition_name": part_name,
                    "partition_names": [],
                    "predicate_sql": rendered_base,
                }
                for idx, (part_name, _) in enumerate(dws_part_entries)
            ]
            return {
                "strategy_used": "partition",
                "strategy_label": f"DWS 分区并行 ({len(shards)} 分区)",
                "estimated_rows": est_rows,
                "shards": shards,
            }
        group_cnt = min(len(dws_part_entries), max(target_n * 4, 32))
        groups = _pack_dws_partition_groups(dws_part_entries, group_cnt)
        shards = [
            {
                "shard_idx": idx,
                "label": f"分区组 #{idx + 1} ({len(grp)} 分区)",
                "partition_name": "",
                "partition_names": grp,
                "predicate_sql": rendered_base,
            }
            for idx, grp in enumerate(groups)
        ]
        return {
            "strategy_used": "partition",
            "strategy_label": f"DWS 分区分组并行 ({len(dws_part_entries)} 分区 → {len(shards)} 组)",
            "estimated_rows": est_rows,
            "shards": shards,
        }

    # 1.6 星环 Inceptor 分区表并行切片（支持 WHERE 分区精确剪枝、最多 5000 分区均衡分组与默认分区兜底）
    inc_parts = stats.get("inceptor_partitions") or []
    if dt == "INCEPTOR" and len(inc_parts) >= 2 and strategy in ("auto", "partition") and not explicit_col:
        pruned_parts = _prune_inceptor_partitions_by_where(inc_parts, rendered_base)
        if pruned_parts is not None:
            if len(pruned_parts) <= 1:
                lbl = f"分区 {pruned_parts[0]['label']}" if pruned_parts else "条件匹配分区(0命中)"
                return {
                    "strategy_used": "partition",
                    "strategy_label": (
                        f"Inceptor 分区精确剪枝 (1/{len(inc_parts)} 分区)"
                        if pruned_parts
                        else f"Inceptor 分区精确剪枝 (0/{len(inc_parts)} 命中)"
                    ),
                    "estimated_rows": est_rows,
                    "shards": [
                        {
                            "shard_idx": 0,
                            "label": lbl,
                            "predicate_sql": rendered_base,
                        }
                    ],
                }
            inc_parts = pruned_parts
        if len(inc_parts) <= INCEPTOR_DIRECT_PARTITIONS_LIMIT:
            shards = [
                {
                    "shard_idx": idx,
                    "label": f"分区 {p['label']}",
                    "predicate_sql": _combine_predicates(rendered_base, p["predicate"]),
                }
                for idx, p in enumerate(inc_parts)
            ]
            return {
                "strategy_used": "partition",
                "strategy_label": f"Inceptor 分区并行 ({len(shards)} 分区)",
                "estimated_rows": est_rows,
                "shards": shards,
            }
        group_cnt = min(len(inc_parts), max(target_n * 4, 32))
        grouped = _pack_inceptor_partition_groups(inc_parts, group_cnt)
        shards = [
            {
                "shard_idx": idx,
                "label": g["label"],
                "predicate_sql": _combine_predicates(rendered_base, g["predicate"]),
            }
            for idx, g in enumerate(grouped)
        ]
        return {
            "strategy_used": "partition",
            "strategy_label": f"Inceptor 分区分组并行 ({len(inc_parts)} 分区 → {len(shards)} 组)",
            "estimated_rows": est_rows,
            "shards": shards,
        }

    # 1.6b 星环 Inceptor / ArgoDB 零扫表 RANGE / LIST 分区 DDL 精确切片（避免退化为单流顺序读）
    inc_rng = stats.get("inceptor_range_info")
    if dt == "INCEPTOR" and isinstance(inc_rng, dict) and strategy in ("auto", "partition") and not explicit_col:
        r_col = str(inc_rng.get("col") or "").strip()
        r_bounds: List[Tuple[str, str, str]] = list(inc_rng.get("bounds") or [])
        if r_col and r_bounds:
            q_rcol = quote_ident(r_col, "INCEPTOR")
            if len(r_bounds) > INCEPTOR_DIRECT_PARTITIONS_LIMIT:
                goal_cuts = min(len(r_bounds), max(target_n * 2, 16))
                sampled = [r_bounds[(i * len(r_bounds)) // goal_cuts] for i in range(goal_cuts)]
                dedup_b: List[Tuple[str, str, str]] = []
                for item in sampled:
                    if not dedup_b or dedup_b[-1][1] != item[1]:
                        dedup_b.append(item)
                r_bounds = dedup_b or r_bounds[:1]
            shards = [
                {
                    "shard_idx": 0,
                    "label": f"Range {r_bounds[0][2]} (< {r_bounds[0][0]})",
                    "predicate_sql": _combine_predicates(rendered_base, f"{q_rcol} < {r_bounds[0][1]}"),
                }
            ]
            for i in range(1, len(r_bounds)):
                prev_raw, prev_lit, _ = r_bounds[i - 1]
                cur_raw, cur_lit, cur_pn = r_bounds[i]
                shards.append(
                    {
                        "shard_idx": len(shards),
                        "label": f"Range {cur_pn} ([{prev_raw}..{cur_raw}))",
                        "predicate_sql": _combine_predicates(
                            rendered_base, f"{q_rcol} >= {prev_lit} AND {q_rcol} < {cur_lit}"
                        ),
                    }
                )
            last_raw, last_lit, _ = r_bounds[-1]
            shards.append(
                {
                    "shard_idx": len(shards),
                    "label": f"Range 尾段 (>= {last_raw})",
                    "predicate_sql": _combine_predicates(rendered_base, f"{q_rcol} >= {last_lit}"),
                }
            )
            if null_fallback:
                shards.append(
                    {
                        "shard_idx": len(shards),
                        "label": f"{r_col} NULL 兜底",
                        "predicate_sql": _combine_predicates(rendered_base, f"{q_rcol} IS NULL"),
                    }
                )
            return {
                "strategy_used": "partition",
                "strategy_label": f"Inceptor Range 分区并行 ({len(shards)} 片)",
                "estimated_rows": est_rows,
                "shards": shards,
            }

    inc_lst = stats.get("inceptor_list_info")
    if dt == "INCEPTOR" and isinstance(inc_lst, dict) and strategy in ("auto", "partition") and not explicit_col:
        l_col = str(inc_lst.get("col") or "").strip()
        l_items: List[Dict[str, Any]] = list(inc_lst.get("items") or [])
        all_lits: List[str] = list(inc_lst.get("all_lits") or [])
        if l_col and len(l_items) >= 2 and all_lits:
            q_lcol = quote_ident(l_col, "INCEPTOR")
            group_n = min(len(l_items), INCEPTOR_DIRECT_PARTITIONS_LIMIT)
            buckets_l: List[List[Dict[str, Any]]] = [[] for _ in range(group_n)]
            for idx, it in enumerate(l_items):
                buckets_l[(idx * group_n) // len(l_items)].append(it)
            shards = []
            for grp in buckets_l:
                if not grp:
                    continue
                grp_lits = [lit for it in grp for lit in it["lits"]]
                in_pred = (
                    f"{q_lcol} = {grp_lits[0]}"
                    if len(grp_lits) == 1
                    else f"{q_lcol} IN ({', '.join(grp_lits)})"
                )
                lbl = f"List 分区 {grp[0]['name']}" if len(grp) == 1 else f"List 分区组 ({len(grp)} 分区)"
                shards.append(
                    {
                        "shard_idx": len(shards),
                        "label": lbl,
                        "predicate_sql": _combine_predicates(rendered_base, in_pred),
                    }
                )
            rem_pred = f"({q_lcol} NOT IN ({', '.join(all_lits)}) OR {q_lcol} IS NULL)"
            shards.append(
                {
                    "shard_idx": len(shards),
                    "label": f"{l_col} DEFAULT/NULL 兜底",
                    "predicate_sql": _combine_predicates(rendered_base, rem_pred),
                }
            )
            return {
                "strategy_used": "partition",
                "strategy_label": f"Inceptor List 分区并行 ({len(shards)} 片)",
                "estimated_rows": est_rows,
                "shards": shards,
            }

    # 1.7 星环 Inceptor 原生分桶表并行（TABLESAMPLE(BUCKET i OUT OF d)，直读物理桶文件零重复扫描）
    inc_buckets = int(stats.get("inceptor_num_buckets") or 0)
    if dt == "INCEPTOR" and inc_buckets >= 2 and strategy in ("auto", "inceptor_bucket") and not explicit_col:
        divisor = _choose_bucket_divisor(inc_buckets, target_n)
        if divisor >= 2:
            shards = [
                {
                    "shard_idx": i,
                    "label": f"分桶 #{i + 1}/{divisor}",
                    "predicate_sql": rendered_base,
                    "table_sample_sql": f"TABLESAMPLE(BUCKET {i + 1} OUT OF {divisor})",
                }
                for i in range(divisor)
            ]
            return {
                "strategy_used": "inceptor_bucket",
                "strategy_label": f"Inceptor 分桶并行 ({inc_buckets} 桶 → {len(shards)} 片)",
                "estimated_rows": est_rows,
                "shards": shards,
            }

    # 1.8 华为 DWS MPP 物理 DN 并行（xc_node_id：仅非复制表 H/N/G/L/M，无需主键与分区即可并行吐流！）
    dws_dns: List[int] = list(stats.get("dws_dn_node_ids") or [])
    has_xc_col_collision = any(
        str(c.get("column_name") or c.get("source_column") or "").strip().lower() == "xc_node_id"
        for c in columns
    )
    if (
        dt == "DWS"
        and len(dws_dns) >= 2
        and not has_xc_col_collision
        and strategy in ("auto", "dws_dn")
        and (strategy == "dws_dn" or not explicit_col)
    ):
        k = min(len(dws_dns), max(2, target_n))
        dn_buckets: List[List[int]] = [[] for _ in range(k)]
        for idx, nid in enumerate(dws_dns):
            dn_buckets[idx % k].append(nid)
        shards = []
        for idx, grp in enumerate(dn_buckets):
            if not grp:
                continue
            pred = (
                f"xc_node_id = {grp[0]}"
                if len(grp) == 1
                else f"xc_node_id IN ({', '.join(str(x) for x in grp)})"
            )
            shards.append(
                {
                    "shard_idx": len(shards),
                    "label": f"DN 组 #{len(shards) + 1} ({len(grp)} DN)",
                    "predicate_sql": _combine_predicates(rendered_base, pred),
                }
            )
        if len(shards) >= 2:
            return {
                "strategy_used": "dws_dn",
                "strategy_label": f"DWS 物理 DN 并行 ({len(dws_dns)} DN → {len(shards)} 片)",
                "estimated_rows": est_rows,
                "shards": shards,
            }

    # 2. SQLite 物理块零重叠切片 (rowid 区间)
    if dt == "SQLITE" and stats.get("has_rowid") and strategy in ("auto", "physical_block") and not explicit_col:
        rmin = int(stats["rowid_min"])
        rmax = int(stats["rowid_max"])
        span = rmax - rmin + 1
        actual_n = min(target_n, max(1, span))
        if actual_n > 1 and span >= actual_n:
            step = (span + actual_n - 1) // actual_n
            shards = []
            for i in range(actual_n):
                lo = rmin + i * step
                hi = min(rmax, lo + step - 1)
                if lo > rmax:
                    break
                pred = f"rowid BETWEEN {lo} AND {hi}"
                shards.append(
                    {
                        "shard_idx": len(shards),
                        "label": f"rowid [{lo}..{hi}]",
                        "predicate_sql": _combine_predicates(rendered_base, pred),
                    }
                )
            return {
                "strategy_used": "physical_block",
                "strategy_label": f"rowid 物理区间 ({len(shards)} 片)",
                "estimated_rows": est_rows,
                "shards": shards,
            }

    # 2.5 显式哈希取模并行（仅用户主动指定 hash_mod 时触发，绝不在 auto 中盲目扫表）
    if strategy == "hash_mod":
        h_col = explicit_col
        if not h_col:
            for c in columns:
                if c.get("is_primary_key"):
                    h_col = str(c.get("column_name") or c.get("source_column") or "")
                    break
        if not h_col and columns:
            h_col = str(columns[0].get("column_name") or columns[0].get("source_column") or "")
        if h_col and target_n >= 2:
            shards = _build_hash_mod_shards(
                dt=dt,
                col_name=h_col,
                target_n=target_n,
                rendered_base=rendered_base,
                null_fallback=null_fallback,
            )
            return {
                "strategy_used": "hash_mod",
                "strategy_label": f"哈希取模({h_col}) · {len(shards)} 片",
                "estimated_rows": est_rows,
                "shards": shards,
            }

    # 3. 数值 / 日期时间区间分片（自动探测数值主键、日期列直方图或用户显式指定列 + 空值兜底）
    split_col = explicit_col
    split_mode = ""  # "numeric" | "temporal"
    if split_col:
        cmeta = _find_column_meta(columns, split_col)
        ctype = str((cmeta or {}).get("data_type") or (cmeta or {}).get("source_type") or "")
        if strategy == "range_time" or _is_time_type(ctype) or (_is_string_type(ctype) and strategy != "range_numeric"):
            split_mode = "temporal"
        else:
            split_mode = "numeric"
    else:
        if strategy in ("auto", "range_numeric"):
            for c in columns:
                if c.get("is_primary_key") and _is_numeric_type(str(c.get("data_type") or c.get("source_type") or "")):
                    split_col = str(c.get("column_name") or c.get("source_column") or "")
                    split_mode = "numeric"
                    break
        if not split_col and strategy == "range_numeric":
            for c in columns:
                if _is_numeric_type(str(c.get("data_type") or c.get("source_type") or "")):
                    split_col = str(c.get("column_name") or c.get("source_column") or "")
                    split_mode = "numeric"
                    break
        if not split_col and strategy in ("auto", "range_time"):
            tc = _auto_pick_time_column(columns)
            if tc is not None:
                split_col = str(tc.get("column_name") or tc.get("source_column") or "")
                split_mode = "temporal"

    if split_col and src_conn_id and strategy in ("auto", "range_numeric", "range_time"):
        q_col = quote_ident(split_col, dt)
        fq = qualify_table(schema_name, table_name, dt)
        stmt_timeout_ms = 8000 if (explicit_col or strategy in ("range_numeric", "range_time")) else 3000
        try:
            with open_readonly_conn(ctx, src_conn_id, timeout_sec=10) as conn:
                if split_mode == "numeric":
                    cut_points: List[int] = []
                    if dt in ("PGSQL", "DWS", "KINGBASE"):
                        cur = conn.cursor()
                        try:
                            try:
                                cur.execute(f"SET LOCAL statement_timeout = {stmt_timeout_ms}")
                            except Exception:
                                pass
                            if not rendered_base:
                                try:
                                    cur.execute(
                                        """
                                        SELECT histogram_bounds::text
                                        FROM pg_stats
                                        WHERE schemaname = %s AND tablename = %s AND attname = %s
                                        LIMIT 1
                                        """,
                                        (schema_name or "public", table_name, split_col),
                                    )
                                    hrow = cur.fetchone()
                                    if hrow and hrow[0]:
                                        raw_items = _parse_pg_array_text(str(hrow[0]))
                                        vals: List[int] = [int(float(p)) for p in raw_items if p]
                                        if len(vals) >= 2 and vals[-1] > vals[0] and target_n > 1:
                                            seen_cuts: set[int] = set()
                                            for i in range(1, target_n):
                                                pos = max(0, min(len(vals) - 1, int(round(i * (len(vals) - 1) / target_n))))
                                                cv = vals[pos]
                                                if cv not in seen_cuts:
                                                    seen_cuts.add(cv)
                                                    cut_points.append(cv)
                                            cut_points.sort()
                                except Exception:
                                    try:
                                        if hasattr(conn, "rollback"):
                                            conn.rollback()
                                        cur.execute(f"SET LOCAL statement_timeout = {stmt_timeout_ms}")
                                    except Exception:
                                        pass
                                    cut_points = []
                            if not cut_points and target_n > 1:
                                w_sql = f" WHERE {rendered_base}" if rendered_base else ""
                                cur.execute(f"SELECT MIN({q_col}), MAX({q_col}) FROM {fq}{w_sql}")
                                row = cur.fetchone()
                                if row and row[0] is not None and row[1] is not None:
                                    lo_v = int(float(row[0]))
                                    hi_v = int(float(row[1]))
                                    if hi_v > lo_v:
                                        span = hi_v - lo_v + 1
                                        actual_n = min(target_n, span)
                                        if actual_n > 1:
                                            step = (span + actual_n - 1) // actual_n
                                            seen_cuts = set()
                                            for i in range(1, actual_n):
                                                cv = lo_v + i * step
                                                if lo_v < cv <= hi_v and cv not in seen_cuts:
                                                    seen_cuts.add(cv)
                                                    cut_points.append(cv)
                                            cut_points.sort()
                        finally:
                            cur.close()
                    elif target_n > 1:
                        w_sql = f" WHERE {rendered_base}" if rendered_base else ""
                        mrows = _exec_ro_rows(conn, dt, f"SELECT MIN({q_col}), MAX({q_col}) FROM {fq}{w_sql}", max_rows=1)
                        row = mrows[0] if mrows else None
                        if row and len(row) >= 2 and row[0] is not None and row[1] is not None:
                            lo_v = int(float(row[0]))
                            hi_v = int(float(row[1]))
                            if hi_v > lo_v:
                                span = hi_v - lo_v + 1
                                actual_n = min(target_n, span)
                                if actual_n > 1:
                                    step = (span + actual_n - 1) // actual_n
                                    seen_cuts = set()
                                    for i in range(1, actual_n):
                                        cv = lo_v + i * step
                                        if lo_v < cv <= hi_v and cv not in seen_cuts:
                                            seen_cuts.add(cv)
                                            cut_points.append(cv)
                                    cut_points.sort()

                    if cut_points:
                        shards = []
                        shards.append(
                            {
                                "shard_idx": len(shards),
                                "label": f"{split_col} < {cut_points[0]}",
                                "predicate_sql": _combine_predicates(rendered_base, f"{q_col} < {cut_points[0]}"),
                            }
                        )
                        for i in range(1, len(cut_points)):
                            a = cut_points[i - 1]
                            b = cut_points[i]
                            shards.append(
                                {
                                    "shard_idx": len(shards),
                                    "label": f"{split_col} [{a}..{b})",
                                    "predicate_sql": _combine_predicates(rendered_base, f"{q_col} >= {a} AND {q_col} < {b}"),
                                }
                            )
                        shards.append(
                            {
                                "shard_idx": len(shards),
                                "label": f"{split_col} >= {cut_points[-1]}",
                                "predicate_sql": _combine_predicates(rendered_base, f"{q_col} >= {cut_points[-1]}"),
                            }
                        )
                        if null_fallback:
                            shards.append(
                                {
                                    "shard_idx": len(shards),
                                    "label": f"{split_col} NULL 兜底",
                                    "predicate_sql": _combine_predicates(rendered_base, f"{q_col} IS NULL"),
                                }
                            )
                        return {
                            "strategy_used": "range_numeric",
                            "strategy_label": f"数值区间({split_col}) · {len(shards)} 片",
                            "estimated_rows": est_rows,
                            "shards": shards,
                        }
                else:
                    # 日期/时间/字符串日期列区间分片：PG/DWS 优先零扫表读取 pg_stats 直方图，显式模式支持 MIN/MAX 切分
                    str_cuts: List[str] = []
                    if dt in ("PGSQL", "DWS", "KINGBASE"):
                        cur = conn.cursor()
                        try:
                            try:
                                cur.execute(f"SET LOCAL statement_timeout = {stmt_timeout_ms}")
                            except Exception:
                                pass
                            if not rendered_base:
                                try:
                                    cur.execute(
                                        """
                                        SELECT histogram_bounds::text
                                        FROM pg_stats
                                        WHERE schemaname = %s AND tablename = %s AND attname = %s
                                        LIMIT 1
                                        """,
                                        (schema_name or "public", table_name, split_col),
                                    )
                                    hrow = cur.fetchone()
                                    if hrow and hrow[0]:
                                        vals_s = _parse_pg_array_text(str(hrow[0]))
                                        if len(vals_s) >= 2 and vals_s[-1] > vals_s[0] and target_n > 1:
                                            seen_s: set[str] = set()
                                            for i in range(1, target_n):
                                                pos = max(0, min(len(vals_s) - 1, int(round(i * (len(vals_s) - 1) / target_n))))
                                                sv = vals_s[pos]
                                                if sv not in seen_s:
                                                    seen_s.add(sv)
                                                    str_cuts.append(sv)
                                            str_cuts.sort()
                                except Exception:
                                    try:
                                        if hasattr(conn, "rollback"):
                                            conn.rollback()
                                        cur.execute(f"SET LOCAL statement_timeout = {stmt_timeout_ms}")
                                    except Exception:
                                        pass
                                    str_cuts = []
                            # 仅在显式指定时间切片/切片列时才做 MIN/MAX（auto 模式严防无索引大表扫表卡体检）
                            if not str_cuts and target_n > 1 and (explicit_col or strategy == "range_time"):
                                w_sql = f" WHERE {rendered_base}" if rendered_base else ""
                                cur.execute(f"SELECT MIN({q_col}), MAX({q_col}) FROM {fq}{w_sql}")
                                row = cur.fetchone()
                                if row and row[0] is not None and row[1] is not None:
                                    str_cuts = _interpolate_temporal_cuts(row[0], row[1], target_n)
                        finally:
                            cur.close()
                    elif target_n > 1 and (explicit_col or strategy == "range_time"):
                        w_sql = f" WHERE {rendered_base}" if rendered_base else ""
                        mrows = _exec_ro_rows(conn, dt, f"SELECT MIN({q_col}), MAX({q_col}) FROM {fq}{w_sql}", max_rows=1)
                        row = mrows[0] if mrows else None
                        if row and len(row) >= 2 and row[0] is not None and row[1] is not None:
                            str_cuts = _interpolate_temporal_cuts(row[0], row[1], target_n)

                    if str_cuts:
                        shards = []
                        lit0 = _sql_escape_literal(str_cuts[0], dt)
                        shards.append(
                            {
                                "shard_idx": len(shards),
                                "label": f"{split_col} < {str_cuts[0]}",
                                "predicate_sql": _combine_predicates(rendered_base, f"{q_col} < {lit0}"),
                            }
                        )
                        for i in range(1, len(str_cuts)):
                            a, b = str_cuts[i - 1], str_cuts[i]
                            la, lb = _sql_escape_literal(a, dt), _sql_escape_literal(b, dt)
                            shards.append(
                                {
                                    "shard_idx": len(shards),
                                    "label": f"{split_col} [{a}..{b})",
                                    "predicate_sql": _combine_predicates(rendered_base, f"{q_col} >= {la} AND {q_col} < {lb}"),
                                }
                            )
                        lit_last = _sql_escape_literal(str_cuts[-1], dt)
                        shards.append(
                            {
                                "shard_idx": len(shards),
                                "label": f"{split_col} >= {str_cuts[-1]}",
                                "predicate_sql": _combine_predicates(rendered_base, f"{q_col} >= {lit_last}"),
                            }
                        )
                        if null_fallback:
                            shards.append(
                                {
                                    "shard_idx": len(shards),
                                    "label": f"{split_col} NULL 兜底",
                                    "predicate_sql": _combine_predicates(rendered_base, f"{q_col} IS NULL"),
                                }
                            )
                        return {
                            "strategy_used": "range_time",
                            "strategy_label": f"日期区间({split_col}) · {len(shards)} 片",
                            "estimated_rows": est_rows,
                            "shards": shards,
                        }
        except Exception:
            # 非数值/无直方图或查询超时降级时平滑回落，绝不卡死前端
            pass

    # 3.5 PG / Kingbase 行存表 ctid 物理页区间切分（无需索引、每页严格只扫 1 次、开区间末片覆盖新写入页）
    relpages = int(stats.get("relpages") or 0)
    if (
        dt in ("PGSQL", "KINGBASE")
        and not stats.get("is_cstore")
        and str(stats.get("relkind") or "r") == "r"
        and relpages >= 256
        and target_n >= 2
        and strategy in ("auto", "ctid")
    ):
        actual_n = min(target_n, max(2, relpages // 64))
        step = max(1, relpages // actual_n)
        page_cuts = [i * step for i in range(1, actual_n) if 0 < i * step < relpages]
        if page_cuts:
            shards = [
                {
                    "shard_idx": 0,
                    "label": f"ctid [0..{page_cuts[0]})",
                    "predicate_sql": _combine_predicates(rendered_base, f"ctid < '({page_cuts[0]},0)'::tid"),
                }
            ]
            for i in range(1, len(page_cuts)):
                a, b = page_cuts[i - 1], page_cuts[i]
                shards.append(
                    {
                        "shard_idx": len(shards),
                        "label": f"ctid [{a}..{b})",
                        "predicate_sql": _combine_predicates(
                            rendered_base, f"ctid >= '({a},0)'::tid AND ctid < '({b},0)'::tid"
                        ),
                    }
                )
            shards.append(
                {
                    "shard_idx": len(shards),
                    "label": f"ctid [{page_cuts[-1]}..+∞)",
                    "predicate_sql": _combine_predicates(rendered_base, f"ctid >= '({page_cuts[-1]},0)'::tid"),
                }
            )
            return {
                "strategy_used": "ctid",
                "strategy_label": f"ctid 物理页区间 ({len(shards)} 片)",
                "estimated_rows": est_rows,
                "shards": shards,
            }

    # 4. 无安全切分键时的铁律：源端单流顺序读 + 本机内存扇出并发写（零重复扫描）
    w_cnt = int(perf_cfg.get("writer_concurrency") or 4)
    return {
        "strategy_used": "single_stream_fanout",
        "strategy_label": f"单流顺序读 + 本机 {w_cnt} 路扇出写",
        "estimated_rows": est_rows,
        "shards": [{"shard_idx": 0, "label": "顺序流(本机扇出)", "predicate_sql": rendered_base}],
    }


def compute_job_fingerprint(
    *,
    job_mode: str,
    src_fp: str,
    tgt_fp: str,
    archive_path: str,
    write_mode: str,
    table_plans: Sequence[Dict[str, Any]],
) -> str:
    """计算唯一断点指纹：包含两端真实端点、表名、模式与分片规则，杜绝跨库同名表串用断点."""
    def _shard_sig(s: Dict[str, Any]) -> str:
        parts = [
            str(s.get("partition_name") or ""),
            ",".join(str(p) for p in (s.get("partition_names") or [])),
            str(s.get("table_sample_sql") or ""),
            str(s.get("predicate_sql") or ""),
        ]
        if any(parts[:3]):
            return "|".join(parts)
        return parts[3]

    canonical = {
        "job_mode": str(job_mode or "db2db"),
        "src_fp": src_fp,
        "tgt_fp": tgt_fp,
        "archive_path": os.path.normcase(os.path.abspath(archive_path)) if archive_path else "",
        "write_mode": str(write_mode or "append"),
        "tables": [
            {
                "src": f"{t.get('src_schema', '')}.{t.get('src_table', '')}",
                "tgt": f"{t.get('tgt_schema', '')}.{t.get('tgt_table', '')}",
                "shards": [_shard_sig(s) for s in (t.get("shards") or [])],
                **(
                    {"csv_path": str(t.get("csv_path") or ""), "csv_size": int((t.get("csv_info") or {}).get("file_size_bytes") or 0)}
                    if str(job_mode or "").lower() == "csv_import"
                    else {}
                ),
                **(
                    {
                        "source_sql": str(t.get("source_sql") or ""),
                        "row_limit": int(t.get("row_limit") or 0),
                        "output_filename": str(t.get("output_filename") or ""),
                    }
                    if str(job_mode or "").lower() == "csv_export"
                    else {}
                ),
                **(
                    {"delete_where": str(t.get("delete_where_sql") or "")}
                    if str(t.get("delete_where_sql") or "").strip()
                    else {}
                ),
            }
            for t in table_plans
        ],
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
