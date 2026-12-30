"""跨库并发数据轧差核对引擎：总行数 + Decimal 精确金额/数值列汇总比对 (reconciler.py)."""

from __future__ import annotations

import concurrent.futures
import decimal
import time
from typing import Any, Dict, List, Optional, Sequence

from .db_session import open_readonly_conn
from .masking import render_sql_variables
from .type_mapper import normalize_dialect, qualify_table, quote_ident


def _to_decimal(val: Any) -> decimal.Decimal:
    if val is None or val == "":
        return decimal.Decimal("0")
    if isinstance(val, decimal.Decimal):
        return val
    try:
        return decimal.Decimal(str(val))
    except Exception:
        return decimal.Decimal("0")


def _query_side_metrics(
    ctx: Any,
    connection_id: str,
    schema_name: str,
    table_name: str,
    sum_columns: Sequence[str],
    where_sql: str,
) -> Dict[str, Any]:
    prof = ctx.connection_hub.require_profile(connection_id)
    dt = normalize_dialect(getattr(prof, "db_type", ""))
    fq = qualify_table(schema_name, table_name, dt)
    exprs = ["COUNT(*)"]
    clean_cols = [str(c).strip() for c in sum_columns if str(c).strip()]
    for col in clean_cols:
        qc = quote_ident(col, dt)
        exprs.append(f"SUM({qc})")
        exprs.append(f"SUM(CASE WHEN {qc} IS NULL THEN 1 ELSE 0 END)")
    where_clause = f" WHERE {where_sql}" if where_sql else ""
    sql = f"SELECT {', '.join(exprs)} FROM {fq}{where_clause}"

    t0 = time.perf_counter()
    row = None
    with open_readonly_conn(ctx, connection_id, timeout_sec=120) as conn:
        if dt == "INCEPTOR" or not hasattr(conn, "cursor"):
            if hasattr(conn, "execute_query"):
                rows = conn.execute_query(sql, max_rows=1) or []
                row = rows[0] if rows else None
        else:
            cur = conn.cursor()
            try:
                cur.execute(sql)
                row = cur.fetchone()
            finally:
                cur.close()
    elapsed_ms = int((time.perf_counter() - t0) * 1000)

    row_count = int(row[0] or 0) if row else 0
    col_stats: Dict[str, Dict[str, Any]] = {}
    for idx, col in enumerate(clean_cols):
        base = 1 + idx * 2
        sum_val = _to_decimal(row[base]) if row and len(row) > base else decimal.Decimal("0")
        null_cnt = int(row[base + 1] or 0) if row and len(row) > base + 1 else 0
        col_stats[col] = {"sum": sum_val, "null_count": null_cnt}
    return {
        "row_count": row_count,
        "columns": col_stats,
        "elapsed_ms": elapsed_ms,
        "sql": sql,
    }


def reconcile_table_pair(
    ctx: Any,
    *,
    src_conn_id: str,
    src_schema: str,
    src_table: str,
    tgt_conn_id: str,
    tgt_schema: str,
    tgt_table: str,
    sum_columns: Optional[Sequence[Dict[str, str]]] = None,
    src_where: str = "",
    tgt_where: str = "",
    variables: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """并发对单组源表与目标表执行总行数 + 多列金额 Decimal 精确轧差."""
    pairs = list(sum_columns or [])
    src_cols = [str(p.get("source_column") or p.get("column") or "") for p in pairs]
    tgt_cols = [str(p.get("target_column") or p.get("source_column") or p.get("column") or "") for p in pairs]
    w_src = render_sql_variables(src_where, variables)
    w_tgt = render_sql_variables(tgt_where or src_where, variables)

    t0 = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f_src = pool.submit(_query_side_metrics, ctx, src_conn_id, src_schema, src_table, src_cols, w_src)
        f_tgt = pool.submit(_query_side_metrics, ctx, tgt_conn_id, tgt_schema, tgt_table, tgt_cols, w_tgt)
        src_res = f_src.result()
        tgt_res = f_tgt.result()

    row_diff = tgt_res["row_count"] - src_res["row_count"]
    col_diffs: List[Dict[str, Any]] = []
    all_matched = row_diff == 0

    for sc, tc in zip(src_cols, tgt_cols):
        if not sc or not tc:
            continue
        s_val = src_res["columns"].get(sc, {}).get("sum", decimal.Decimal("0"))
        t_val = tgt_res["columns"].get(tc, {}).get("sum", decimal.Decimal("0"))
        s_null = int(src_res["columns"].get(sc, {}).get("null_count", 0))
        t_null = int(tgt_res["columns"].get(tc, {}).get("null_count", 0))
        diff = (t_val - s_val).normalize()
        # 容忍 SQLite 弱浮点精度尾巴 (1e-9)，精确 Decimal 保持零误差
        matched = (abs(diff) <= decimal.Decimal("1e-9")) and (s_null == t_null)
        if not matched:
            all_matched = False
        col_diffs.append(
            {
                "source_column": sc,
                "target_column": tc,
                "source_sum": format(s_val, "f"),
                "target_sum": format(t_val, "f"),
                "diff": "0" if abs(diff) <= decimal.Decimal("1e-9") else format(diff, "f"),
                "source_nulls": s_null,
                "target_nulls": t_null,
                "matched": matched,
            }
        )

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return {
        "table_key": f"{src_schema}.{src_table}" if src_schema else src_table,
        "target_key": f"{tgt_schema}.{tgt_table}" if tgt_schema else tgt_table,
        "source_rows": src_res["row_count"],
        "target_rows": tgt_res["row_count"],
        "row_diff": row_diff,
        "columns": col_diffs,
        "matched": all_matched,
        "elapsed_ms": elapsed_ms,
    }


def reconcile_target_against_expected(
    ctx: Any,
    *,
    source_key: str,
    tgt_conn_id: str,
    tgt_schema: str,
    tgt_table: str,
    expected_rows: int,
    allow_preexisting_rows: bool = False,
    tgt_where: str = "",
    variables: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """核对 CSV 导入或归档还原后的目标表行数（支持全量精确核对与追加模式下限核对）."""
    w_tgt = render_sql_variables(tgt_where, variables)
    t0 = time.perf_counter()
    tgt_res = _query_side_metrics(ctx, tgt_conn_id, tgt_schema, tgt_table, [], w_tgt)
    tgt_rows = int(tgt_res["row_count"])
    exp = max(0, int(expected_rows))
    row_diff = tgt_rows - exp
    matched = (tgt_rows >= exp) if (allow_preexisting_rows and not w_tgt) else (row_diff == 0)
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return {
        "table_key": source_key,
        "target_key": f"{tgt_schema}.{tgt_table}" if tgt_schema else tgt_table,
        "source_rows": exp,
        "target_rows": tgt_rows,
        "row_diff": row_diff,
        "columns": [],
        "matched": matched,
        "elapsed_ms": elapsed_ms,
    }


def reconcile_source_against_exported(
    ctx: Any,
    *,
    src_conn_id: str,
    src_schema: str,
    src_table: str,
    exported_rows: int,
    src_where: str = "",
    source_sql: str = "",
    row_limit: int = 0,
    variables: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """核对 CSV 导出产物行数与源表或只读 SQL 结果行数是否一致."""
    t0 = time.perf_counter()
    clean_sql = str(source_sql or "").strip()
    if clean_sql:
        prof = ctx.connection_hub.require_profile(src_conn_id)
        dt = normalize_dialect(getattr(prof, "db_type", ""))
        rendered_sql = render_sql_variables(clean_sql, variables).rstrip(";").strip()
        cnt_sql = f"SELECT COUNT(*) FROM ({rendered_sql}) AS _dog_rec_cnt"
        if dt in ("ORACLE", "DM8"):
            cnt_sql = f"SELECT COUNT(*) FROM ({rendered_sql}) _dog_rec_cnt"
        row = None
        with open_readonly_conn(ctx, src_conn_id, timeout_sec=120) as conn:
            if dt == "INCEPTOR" or not hasattr(conn, "cursor"):
                if hasattr(conn, "execute_query"):
                    rows = conn.execute_query(cnt_sql, max_rows=1) or []
                    row = rows[0] if rows else None
            else:
                cur = conn.cursor()
                try:
                    cur.execute(cnt_sql)
                    row = cur.fetchone()
                finally:
                    cur.close()
        src_rows = int(row[0] or 0) if row else 0
        tkey = src_table or "custom_sql"
    else:
        w_src = render_sql_variables(src_where, variables)
        src_res = _query_side_metrics(ctx, src_conn_id, src_schema, src_table, [], w_src)
        src_rows = int(src_res["row_count"])
        tkey = f"{src_schema}.{src_table}" if src_schema else src_table

    if int(row_limit or 0) > 0:
        src_rows = min(src_rows, int(row_limit))
    exp = max(0, int(exported_rows))
    row_diff = exp - src_rows
    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return {
        "table_key": tkey,
        "target_key": "CSV 导出文件",
        "source_rows": src_rows,
        "target_rows": exp,
        "row_diff": row_diff,
        "columns": [],
        "matched": row_diff == 0,
        "elapsed_ms": elapsed_ms,
    }
