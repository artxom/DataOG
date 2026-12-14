"""智能分片规划器、五级自适应通道选择器与三档性能预设 (planner.py).

核心目标：
1. 彻底告别盲目 MOD(hash) 导致的源库 N 倍全表扫描；
2. 遵循「同实例内推 -> 自定义条件 -> 分区裁剪 -> 物理块(ctid/ROWID/rowid) -> 索引数值/时间分位数(+空值兜底) -> 单流顺序读扇出并发写」决策树；
3. 按源/目标库类型、是否启用脱敏与 Rust Sidecar 就绪态自动择优选择 Tier 0~4 通道。
"""

from __future__ import annotations

import hashlib
import json
import os
from typing import Any, Dict, List, Optional, Sequence

from .db_session import get_endpoint_fingerprint, open_readonly_conn
from .masking import has_active_masking, render_sql_variables
from .type_mapper import normalize_dialect, qualify_table, quote_ident

RUST_NATIVE_DIALECTS = frozenset({"DWS", "PGSQL", "KINGBASE", "INCEPTOR", "MYSQL", "OCEANBASE", "TIDB", "GBASE", "DORIS", "STARROCKS", "SQLITE"})

PERF_PRESETS: Dict[str, Dict[str, Any]] = {
    "gentle": {
        "id": "gentle",
        "name": "温和守护",
        "tag": "生产源库默认",
        "reader_concurrency": 2,
        "writer_concurrency": 4,
        "batch_size": 10000,
        "memory_budget_mb": 256,
        "chunk_bytes_mb": 4,
        "commit_bytes_mb": 32,
        "drop_indexes": False,
        "lag_limit_ms": 2000,
        "shard_sleep_ms": 50,
        "null_fallback_shard": True,
        "desc": "低并发护栏 · 主备延迟监测 · 零业务扰动",
    },
    "balanced": {
        "id": "balanced",
        "name": "均衡高速",
        "tag": "推荐",
        "reader_concurrency": 4,
        "writer_concurrency": 8,
        "batch_size": 20000,
        "memory_budget_mb": 1024,
        "chunk_bytes_mb": 8,
        "commit_bytes_mb": 64,
        "drop_indexes": True,
        "lag_limit_ms": 5000,
        "shard_sleep_ms": 0,
        "null_fallback_shard": True,
        "desc": "读写解耦并发 · 64MB 大窗口提交 · 稳定高速",
    },
    "turbo": {
        "id": "turbo",
        "name": "本机满血",
        "tag": "应急大表",
        "reader_concurrency": 8,
        "writer_concurrency": 16,
        "batch_size": 50000,
        "memory_budget_mb": 3072,
        "chunk_bytes_mb": 16,
        "commit_bytes_mb": 128,
        "drop_indexes": True,
        "lag_limit_ms": 0,
        "shard_sleep_ms": 0,
        "null_fallback_shard": True,
        "desc": "榨干多核 CPU、内存缓冲与网卡 · 128MB 极速搬运",
    },
}


def resolve_perf_config(preset_id: str, advanced: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    base = dict(PERF_PRESETS.get(str(preset_id or "balanced").lower(), PERF_PRESETS["balanced"]))
    cpu_cnt = max(2, os.cpu_count() or 4)
    adv = advanced or {}
    if "reader_concurrency" in adv and adv["reader_concurrency"] is not None:
        base["reader_concurrency"] = max(1, min(32, int(adv["reader_concurrency"])))
    else:
        base["reader_concurrency"] = min(base["reader_concurrency"], max(2, cpu_cnt))
    if "writer_concurrency" in adv and adv["writer_concurrency"] is not None:
        base["writer_concurrency"] = max(1, min(32, int(adv["writer_concurrency"])))
    else:
        base["writer_concurrency"] = min(base["writer_concurrency"], max(4, cpu_cnt * 2))
    if "batch_size" in adv and adv["batch_size"] is not None:
        base["batch_size"] = max(500, min(100000, int(adv["batch_size"])))
    if "memory_budget_mb" in adv and adv["memory_budget_mb"] is not None:
        base["memory_budget_mb"] = max(64, min(8192, int(adv["memory_budget_mb"])))
    if "chunk_bytes_mb" in adv and adv["chunk_bytes_mb"] is not None:
        base["chunk_bytes_mb"] = max(1, min(64, int(adv["chunk_bytes_mb"])))
    if "commit_bytes_mb" in adv and adv["commit_bytes_mb"] is not None:
        base["commit_bytes_mb"] = max(8, min(256, int(adv["commit_bytes_mb"])))
    for bkey in ("drop_indexes", "null_fallback_shard"):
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
) -> Dict[str, Any]:
    """根据两端指纹、方言家族、脱敏配置与 Rust Sidecar 就绪态自动择优决定数据通道."""
    mode = str(job_mode or "db2db").lower()
    src_dt = normalize_dialect(getattr(src_profile, "db_type", "")) if src_profile else ""
    tgt_dt = normalize_dialect(getattr(tgt_profile, "db_type", "")) if tgt_profile else ""
    src_rust_ok = _is_rust_capable_profile(src_profile)
    tgt_rust_ok = _is_rust_capable_profile(tgt_profile)
    masking_on = has_active_masking(column_mappings)

    if mode == "export":
        if rust_sidecar_ready and src_rust_ok:
            return {
                "tier": 1,
                "engine": "rust_sidecar",
                "highway": f"Rust {archive_compression.upper()} 并发归档",
                "zero_parse": not masking_on,
            }
        return {
            "tier": 3,
            "engine": "builtin",
            "highway": f"内置 {archive_compression.upper()} 流式归档",
            "zero_parse": False,
        }

    if mode == "restore":
        if rust_sidecar_ready and tgt_rust_ok:
            return {
                "tier": 1,
                "engine": "rust_sidecar",
                "highway": f"Rust 归档直灌 ({tgt_dt})",
                "zero_parse": not masking_on,
            }
        return {
            "tier": 3,
            "engine": "builtin",
            "highway": f"内置批量还原 ({tgt_dt})",
            "zero_parse": False,
        }

    # db2db
    src_fp = get_endpoint_fingerprint(src_profile)
    tgt_fp = get_endpoint_fingerprint(tgt_profile)
    if src_fp and src_fp == tgt_fp and not masking_on:
        return {
            "tier": 0,
            "engine": "in_db_pushdown",
            "highway": "Tier 0 · 同实例库内直传 (0 网卡)",
            "zero_parse": True,
        }

    if rust_sidecar_ready and src_rust_ok and tgt_rust_ok:
        if tgt_dt in ("DORIS", "STARROCKS"):
            return {
                "tier": 2,
                "engine": "rust_sidecar",
                "highway": "Tier 2 · Rust HTTP Stream Load 并发管道",
                "zero_parse": False,
            }
        if src_dt in ("DWS", "PGSQL", "KINGBASE") and tgt_dt in ("DWS", "PGSQL", "KINGBASE") and not masking_on:
            return {
                "tier": 1,
                "engine": "rust_sidecar",
                "highway": "Tier 1 · Rust COPY 零解析直通",
                "zero_parse": True,
            }
        if src_dt == "INCEPTOR" or tgt_dt == "INCEPTOR":
            return {
                "tier": 2,
                "engine": "rust_sidecar",
                "highway": (
                    f"Tier 2 · Rust Inceptor 并发脱敏管道 ({src_dt}→{tgt_dt})"
                    if masking_on
                    else f"Tier 2 · Rust Inceptor 流式直通 ({src_dt}→{tgt_dt})"
                ),
                "zero_parse": False,
            }
        return {
            "tier": 2,
            "engine": "rust_sidecar",
            "highway": "Tier 2 · Rust 并发脱敏管道" if masking_on else "Tier 2 · Rust 异构原生管道",
            "zero_parse": False,
        }

    # 内置纯 Python 协议高速通道
    if src_dt in ("DWS", "PGSQL", "KINGBASE") and tgt_dt in ("DWS", "PGSQL", "KINGBASE"):
        return {
            "tier": 3,
            "engine": "builtin",
            "highway": "Tier 3 · 内置 psycopg2 COPY 流直通" if not masking_on else "Tier 3 · 内置 COPY + 脱敏管道",
            "zero_parse": not masking_on,
        }
    if tgt_dt in ("DORIS", "STARROCKS"):
        return {
            "tier": 3,
            "engine": "builtin",
            "highway": "Tier 3 · 内置 HTTP Stream Load",
            "zero_parse": False,
        }
    if src_dt in ("DM8", "ORACLE", "DB2", "CUSTOM_JDBC") or tgt_dt in ("DM8", "ORACLE", "DB2", "CUSTOM_JDBC"):
        return {
            "tier": 3,
            "engine": "builtin",
            "highway": "Tier 3 · 内置 JDBC Batch 流式通道",
            "zero_parse": False,
        }
    if src_dt == "INCEPTOR" or tgt_dt == "INCEPTOR":
        return {
            "tier": 3,
            "engine": "builtin",
            "highway": "Tier 3 · 内置 Inceptor 分区批量通道",
            "zero_parse": False,
        }
    return {
        "tier": 3,
        "engine": "builtin",
        "highway": f"Tier 3 · 内置协议批量通道 ({src_dt}→{tgt_dt})",
        "zero_parse": False,
    }


def _is_numeric_type(dtype: str) -> bool:
    low = str(dtype or "").lower()
    return any(tok in low for tok in ("int", "serial", "number", "numeric", "decimal")) and "varchar" not in low


def _is_time_type(dtype: str) -> bool:
    low = str(dtype or "").lower()
    return any(tok in low for tok in ("date", "time"))


def _combine_predicates(base_where: str, shard_pred: str) -> str:
    b = str(base_where or "").strip()
    s = str(shard_pred or "").strip()
    if b and s:
        return f"({b}) AND ({s})"
    return b or s


def probe_source_table_stats(
    ctx: Any,
    connection_id: str,
    schema_name: str,
    table_name: str,
    base_where: str = "",
) -> Dict[str, Any]:
    """轻量探测源表行数估算、SQLite rowid 边界或分区特征（不触发全表扫崩溃）."""
    prof = ctx.connection_hub.require_profile(connection_id)
    dt = normalize_dialect(getattr(prof, "db_type", ""))
    fq = qualify_table(schema_name, table_name, dt)
    stats: Dict[str, Any] = {
        "estimated_rows": 0,
        "has_rowid": False,
        "rowid_min": None,
        "rowid_max": None,
        "partitions": [],
    }
    try:
        with open_readonly_conn(ctx, connection_id, timeout_sec=12) as conn:
            if dt == "INCEPTOR":
                if hasattr(conn, "execute_query"):
                    try:
                        prows = conn.execute_query(f"SHOW PARTITIONS {fq}", max_rows=257) or []
                        if 2 <= len(prows) <= 256:
                            part_preds: List[Dict[str, str]] = []
                            valid = True
                            for r in prows:
                                spec = str(r[0] if r else "").strip()
                                if not spec or "=" not in spec or "__HIVE_DEFAULT_PARTITION__" in spec:
                                    valid = False
                                    break
                                clauses: List[str] = []
                                for seg in spec.split("/"):
                                    if "=" not in seg:
                                        valid = False
                                        break
                                    pk, pv = seg.split("=", 1)
                                    pk = pk.strip()
                                    pv = pv.strip()
                                    if not pk:
                                        valid = False
                                        break
                                    pv_esc = pv.replace("\\", "\\\\").replace("'", "\\'")
                                    clauses.append(f"{quote_ident(pk, 'INCEPTOR')} = '{pv_esc}'")
                                if not valid or not clauses:
                                    valid = False
                                    break
                                part_preds.append({"label": spec, "predicate": " AND ".join(clauses)})
                            if valid and len(part_preds) >= 2:
                                stats["inceptor_partitions"] = part_preds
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
                        SELECT GREATEST(0, COALESCE(c.reltuples, 0))::bigint
                        FROM pg_class c
                        JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = %s AND c.relname = %s
                        """,
                        (schema_name or "public", table_name),
                    )
                    row = cur.fetchone()
                    if row and row[0] is not None:
                        stats["estimated_rows"] = int(row[0])
                    # 轻量探测华为 DWS 原生分区表清单（pg_partition, parttype='p'），同时汇总分区 reltuples 补全父表估算行数
                    if dt == "DWS":
                        try:
                            cur.execute(
                                """
                                SELECT p.relname, GREATEST(0, COALESCE(p.reltuples, 0))::bigint
                                FROM pg_partition p
                                JOIN pg_class c ON p.parentid = c.oid
                                JOIN pg_namespace n ON c.relnamespace = n.oid
                                WHERE n.nspname = %s AND c.relname = %s AND c.relkind = 'r' AND p.parttype = 'p'
                                ORDER BY p.oid
                                LIMIT 513
                                """,
                                (schema_name or "public", table_name),
                            )
                            prows = cur.fetchall() or []
                            # 严禁静默截断分区导致漏数：仅完整返回 <= 512 个分区时采纳分区清单与汇总估算行数
                            if 1 <= len(prows) <= 512:
                                part_names = [str(r[0]).strip() for r in prows if r and str(r[0] or "").strip()]
                                part_rows_sum = sum(
                                    max(0, int(r[1] or 0))
                                    for r in prows
                                    if r and len(r) > 1 and r[1] is not None
                                )
                                if part_rows_sum > stats["estimated_rows"]:
                                    stats["estimated_rows"] = part_rows_sum
                                if len(part_names) >= 2:
                                    stats["partitions"] = part_names
                        except Exception:
                            try:
                                if hasattr(conn, "rollback"):
                                    conn.rollback()
                            except Exception:
                                pass
                            stats["partitions"] = []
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
    """生成零重叠分片清单，确保绝不退化为 N 倍全表扫描."""
    rendered_base = render_sql_variables(base_where, variables)
    clean_custom = [render_sql_variables(p, variables).strip() for p in (custom_predicates or []) if str(p or "").strip()]
    if shard_strategy == "custom" and clean_custom:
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
        probe_source_table_stats(ctx, src_conn_id, schema_name, table_name, rendered_base)
        if src_conn_id
        else {"estimated_rows": 0, "has_rowid": False}
    )
    est_rows = int(stats.get("estimated_rows") or 0)
    target_n = max(1, min(32, int(requested_shards or perf_cfg.get("reader_concurrency") or 4)))
    null_fallback = bool(perf_cfg.get("null_fallback_shard", True))

    # 小表（< 5000 行）直接单流直通，避免切片开销
    if 0 < est_rows < 5000 and shard_strategy == "auto" and requested_shards <= 1:
        return {
            "strategy_used": "single_stream",
            "strategy_label": "单流顺序直通",
            "estimated_rows": est_rows,
            "shards": [{"shard_idx": 0, "label": "全表顺序流", "predicate_sql": rendered_base}],
        }

    # 1.5 华为 DWS 原生分区表并行切片（PARTITION ("part_name") 零重复扫描，无需数值主键）
    dws_parts = [str(p).strip() for p in (stats.get("partitions") or []) if str(p or "").strip()]
    if dt == "DWS" and len(dws_parts) >= 2 and shard_strategy in ("auto", "partition"):
        shards = [
            {
                "shard_idx": idx,
                "label": f"分区 {part_name}",
                "partition_name": part_name,
                "predicate_sql": rendered_base,
            }
            for idx, part_name in enumerate(dws_parts)
        ]
        return {
            "strategy_used": "partition",
            "strategy_label": f"DWS 分区并行 ({len(shards)} 分区)",
            "estimated_rows": est_rows,
            "shards": shards,
        }

    # 1.6 星环 Inceptor 分区表并行切片（SHOW PARTITIONS 零全扫并发读取）
    inc_parts = stats.get("inceptor_partitions") or []
    if dt == "INCEPTOR" and len(inc_parts) >= 2 and shard_strategy in ("auto", "partition"):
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

    # 2. 物理块零重叠切片 (SQLite rowid 区间)
    if dt == "SQLITE" and stats.get("has_rowid") and shard_strategy in ("auto", "physical_block"):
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

    # 3. 数值区间分片（自动探测主键或显式指定列 + 默认空值兜底分片）
    split_col = str(shard_column or "").strip()
    if not split_col and shard_strategy in ("auto", "range_numeric"):
        for c in columns:
            if c.get("is_primary_key") and _is_numeric_type(str(c.get("data_type") or c.get("source_type") or "")):
                split_col = str(c.get("column_name") or c.get("source_column") or "")
                break

    if split_col and src_conn_id and shard_strategy in ("auto", "range_numeric"):
        q_col = quote_ident(split_col, dt)
        fq = qualify_table(schema_name, table_name, dt)
        try:
            with open_readonly_conn(ctx, src_conn_id, timeout_sec=6) as conn:
                cur = conn.cursor()
                try:
                    # 防止体检阶段在大表上长时间阻塞前端：PG/DWS 强制设置 3s 语句超时并优先读取 pg_stats 直方图
                    # 铁律：两端使用开区间 (< cut_1 与 >= cut_{k}) + 半开中段 [cut_i, cut_{i+1})，
                    # 即使 pg_stats 统计滞后、存在新增行或 DECIMAL 小数值，也 100% 零遗漏零重叠！
                    cut_points: List[int] = []
                    if dt in ("PGSQL", "DWS", "KINGBASE"):
                        try:
                            cur.execute("SET LOCAL statement_timeout = 3000")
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
                                    raw_h = str(hrow[0]).strip().strip("{}")
                                    vals: List[int] = []
                                    for p in raw_h.split(","):
                                        ps = p.strip().strip('"')
                                        if ps:
                                            vals.append(int(float(ps)))
                                    if len(vals) >= 2 and vals[-1] > vals[0] and target_n > 1:
                                        # 从真实分位数直方图等频抽样切分点，数据倾斜时各片负载依然均衡
                                        seen_cuts: set[int] = set()
                                        for i in range(1, target_n):
                                            pos = int(round(i * (len(vals) - 1) / target_n))
                                            pos = max(0, min(len(vals) - 1, pos))
                                            cv = vals[pos]
                                            if cv not in seen_cuts:
                                                seen_cuts.add(cv)
                                                cut_points.append(cv)
                                        cut_points.sort()
                            except Exception:
                                try:
                                    if hasattr(conn, "rollback"):
                                        conn.rollback()
                                    # rollback 会重置当前事务的 SET LOCAL statement_timeout，必须在 MIN/MAX 前重新施加防大表卡死
                                    cur.execute("SET LOCAL statement_timeout = 3000")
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

                    if cut_points:
                        shards = []
                        # 第一片：(-∞, cut_0) — 覆盖全部小于首个切点的历史/样本外数据（SQL 比较自动排除 NULL）
                        shards.append(
                            {
                                "shard_idx": len(shards),
                                "label": f"{split_col} < {cut_points[0]}",
                                "predicate_sql": _combine_predicates(rendered_base, f"{q_col} < {cut_points[0]}"),
                            }
                        )
                        # 中间片：[cut_{i-1}, cut_i) — 半开区间对整数与小数均零缝隙零重叠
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
                        # 末片：[cut_last, +∞) — 覆盖全部晚于 ANALYZE 的新写入大 ID 行，绝不漏数！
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
                finally:
                    cur.close()
        except Exception:
            # 非数值或查询超时降级时平滑回落至单流扇出，绝不卡死前端
            pass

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
                "shards": [
                    f"{s.get('partition_name', '')}|{s.get('predicate_sql', '')}"
                    if s.get("partition_name")
                    else s.get("predicate_sql", "")
                    for s in (t.get("shards") or [])
                ],
            }
            for t in table_plans
        ],
    }
    raw = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]
