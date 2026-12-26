"""Data.O.G v5.0.0 异构/同库全量数据一致性比对引擎 (reconcile_engine.py).

核心架构：
1. 100% 物理只读通道：全部查询通过 `QueryEngine.iter_readonly_batches` / `execute_readonly_aggregate`
   （双模态词法白名单 + 硬件级只读事务 + 无条件回滚），绝不对来源库与目标库产生任何写操作或锁表风险；
2. 自适应双引擎：
   - Phase 1（库内下推聚合初筛）：并行计算行数、按列非空数与数值 SUM/MIN/MAX，千万级大表秒级出健康指纹；
   - Phase 2A（零排序规则错位 · 临时 SQLite 索引流式精确 Diff）：中小表（默认 ≤50 万行）流式分批拉取并在本地
     临时 SQLite 建立归一化主键索引/多重集，彻底免疫 Oracle / MySQL / DWS / Inceptor 之间 ORDER BY 排序
     规则与 NULLS FIRST/LAST 差异，零排序开销、O(1) 内存占用；
   - Phase 2B（跨方言确定性主键区间分桶 + 差异桶精准下钻）：超大表按源端主键区间分片下推并行聚合，
     仅拉取不一致桶执行精确逐行 Diff；
3. 后台多线程任务调度 + SSE 实时进度流 + 协同取消 + SHA-256 回执完整性摘要。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import datetime
import decimal
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from core.platform.context import PlatformContext
from core.platform.dialects import clean_identifier_input, quote_dialect_ident
from core.platform.models import ConnectionProfile
from modules.cross_comparator.whitelist import (
    WhitelistConfig,
    canonical_cell_token,
    parse_json_safe,
    render_filter_sql,
    serialize_raw_display,
    translate_unified_filter,
    values_equal,
)

DEFAULT_STREAMING_THRESHOLD = 500_000
DEFAULT_DIFF_SAMPLE_LIMIT = 1_000
MAX_DIFF_SAMPLE_LIMIT = 10_000
DEFAULT_QUERY_TIMEOUT_SEC = 120
DEFAULT_BUCKET_COUNT = 32
DEFAULT_BATCH_SIZE = 2000

_HUB_LOCK = threading.Lock()
_NUMERIC_TYPE_RE = re.compile(
    r"(?i)\b(?:int|integer|bigint|smallint|tinyint|mediumint|decimal|numeric|number|dec|float|double|real|money|binary_float|binary_double)\b"
)
_STRING_TYPE_RE = re.compile(
    r"(?i)\b(?:char|varchar|varchar2|nvarchar|nvarchar2|nchar|text|clob|string|character)\b"
)


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _make_batch_code() -> str:
    return f"REC-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4].upper()}"


def _is_numeric_type(data_type: str) -> bool:
    return bool(_NUMERIC_TYPE_RE.search(str(data_type or "")))


def _format_table_ref(schema_name: str, table_name: str, db_type: str) -> str:
    tbl = clean_identifier_input(table_name)
    sch = clean_identifier_input(schema_name)
    dt = (db_type or "").strip().upper()
    q_tbl = quote_dialect_ident(tbl, dt)
    if dt == "SQLITE" and (not sch or sch.lower() == "main"):
        return q_tbl
    if sch:
        return f"{quote_dialect_ident(sch, dt)}.{q_tbl}"
    return q_tbl


def _sql_literal(val: Any, db_type: str, is_numeric: bool = False) -> str:
    if val is None:
        return "NULL"
    if is_numeric and isinstance(val, (int, float, decimal.Decimal)) and not isinstance(val, bool):
        return str(val)
    if isinstance(val, (int, float, decimal.Decimal)) and not isinstance(val, bool) and is_numeric:
        return str(val)
    s = serialize_raw_display(val)
    if is_numeric:
        try:
            d = decimal.Decimal(str(s))
            if d.is_finite():
                return str(d)
        except Exception:
            pass
    escaped = str(s).replace("'", "''")
    return f"'{escaped}'"


def _hash_tokens(tokens: Sequence[str]) -> str:
    payload = json.dumps(list(tokens), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _combine_where(base_where: str, extra_pred: str) -> str:
    b = (base_where or "").strip()
    e = (extra_pred or "").strip()
    if b and e:
        return f"({b}) AND ({e})"
    return b or e


class _ReconcileRuntimeHub:
    """绑定于 PlatformContext 的数据核对任务运行态注册表（支持协同取消与多路 SSE 广播）."""

    def __init__(self, activity_hub: Any = None) -> None:
        self._lock = threading.Lock()
        self._cancel_events: Dict[str, threading.Event] = {}
        self._active_runs: Set[str] = set()
        self._run_meta: Dict[str, Dict[str, Any]] = {}
        self._activity_hub: Any = activity_hub
        self._subscribers: Dict[
            str, List[Tuple[asyncio.AbstractEventLoop, asyncio.Queue[Optional[Dict[str, Any]]]]]
        ] = {}

    def register(self, run_id: str, *, title: str = "多维数据核对", stage: str = "初始化核对任务") -> threading.Event:
        now = time.monotonic()
        with self._lock:
            ev = threading.Event()
            self._cancel_events[run_id] = ev
            self._active_runs.add(run_id)
            self._run_meta[run_id] = {
                "title": str(title or "多维数据核对")[:120],
                "stage": str(stage or "核对中")[:120],
                "detail": "",
                "percent": 2.0,
                "started_mono": now,
                "started_at": datetime.datetime.now().isoformat(timespec="seconds"),
                "thread_ident": None,
            }
        if self._activity_hub is not None and hasattr(self._activity_hub, "notify_activity_started"):
            try:
                self._activity_hub.notify_activity_started("reconcile")
            except Exception:
                pass
        return ev

    def update_meta(
        self,
        run_id: str,
        *,
        stage: Optional[str] = None,
        detail: Optional[str] = None,
        percent: Optional[float] = None,
        thread_ident: Optional[int] = None,
    ) -> None:
        with self._lock:
            meta = self._run_meta.get(run_id)
            if meta is None:
                return
            if stage is not None:
                meta["stage"] = str(stage)[:120]
            if detail is not None:
                meta["detail"] = str(detail)[:240]
            if percent is not None:
                meta["percent"] = round(max(0.0, min(100.0, float(percent))), 1)
            if thread_ident is not None:
                meta["thread_ident"] = int(thread_ident)

    def unregister(self, run_id: str) -> None:
        with self._lock:
            self._active_runs.discard(run_id)
            self._cancel_events.pop(run_id, None)
            self._run_meta.pop(run_id, None)
        if self._activity_hub is not None and hasattr(self._activity_hub, "notify_activity_ended"):
            try:
                self._activity_hub.notify_activity_ended()
            except Exception:
                pass

    def list_active_activities(self) -> List[Dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            out: List[Dict[str, Any]] = []
            for rid in sorted(self._active_runs):
                meta = self._run_meta.get(rid) or {}
                out.append(
                    {
                        "id": rid,
                        "layer": "task",
                        "source": "cross_comparator",
                        "source_label": "多维比对",
                        "title": str(meta.get("title") or "多维数据核对"),
                        "stage": str(meta.get("stage") or "核对中"),
                        "detail": str(meta.get("detail") or ""),
                        "percent": meta.get("percent"),
                        "started_at": str(meta.get("started_at") or ""),
                        "elapsed_sec": round(max(0.0, now - float(meta.get("started_mono", now))), 2),
                        "category": "reconcile",
                        "blocking": True,
                        "cancellable": True,
                        "thread_ident": meta.get("thread_ident"),
                        "metadata": {"run_id": rid, "thread_ident": meta.get("thread_ident")},
                    }
                )
            return out

    def is_running(self, run_id: str) -> bool:
        with self._lock:
            return run_id in self._active_runs

    def request_cancel(self, run_id: str) -> bool:
        with self._lock:
            ev = self._cancel_events.get(run_id)
            if ev is not None:
                ev.set()
                return True
            return False

    def cancel_all(self) -> None:
        with self._lock:
            evs = list(self._cancel_events.values())
            rids = list(self._subscribers.keys())
        for ev in evs:
            ev.set()
        for rid in rids:
            self.notify_close(rid)

    def subscribe(
        self,
        run_id: str,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[Optional[Dict[str, Any]]],
    ) -> None:
        with self._lock:
            self._subscribers.setdefault(run_id, []).append((loop, queue))

    def unsubscribe(
        self,
        run_id: str,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[Optional[Dict[str, Any]]],
    ) -> None:
        with self._lock:
            subs = self._subscribers.get(run_id)
            if not subs:
                return
            kept = [(lp, q) for lp, q in subs if q is not queue]
            if kept:
                self._subscribers[run_id] = kept
            else:
                self._subscribers.pop(run_id, None)

    def publish(self, run_id: str, event: Dict[str, Any]) -> None:
        with self._lock:
            subs = list(self._subscribers.get(run_id) or [])
        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(q.put_nowait, event)
            except RuntimeError:
                pass

    def notify_close(self, run_id: str) -> None:
        with self._lock:
            subs = list(self._subscribers.get(run_id) or [])
        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(q.put_nowait, None)
            except RuntimeError:
                pass


def get_reconcile_hub(ctx: PlatformContext) -> _ReconcileRuntimeHub:
    hub = getattr(ctx, "_cmp_reconcile_hub", None)
    if isinstance(hub, _ReconcileRuntimeHub):
        return hub
    with _HUB_LOCK:
        hub = getattr(ctx, "_cmp_reconcile_hub", None)
        if not isinstance(hub, _ReconcileRuntimeHub):
            act_hub = getattr(ctx, "activity_hub", None)
            hub = _ReconcileRuntimeHub(activity_hub=act_hub)
            setattr(ctx, "_cmp_reconcile_hub", hub)
            if act_hub is not None and hasattr(act_hub, "register_provider"):
                act_hub.register_provider(
                    "cross_comparator_reconcile",
                    hub.list_active_activities,
                    cancel_fn=hub.request_cancel,
                )
    return hub


class DataReconcileEngine:
    """全量数据一致性比对引擎（单表精查 & 链路多表批量调度）."""

    def __init__(self, ctx: PlatformContext, service: Any) -> None:
        self.ctx = ctx
        self.service = service
        self.hub = get_reconcile_hub(ctx)

    def start_run(self, payload: Dict[str, Any], *, sync: bool = False) -> Dict[str, Any]:
        """校验配置、创建持久化回执任务，并在后台线程（或 sync=True 同步测试模式）执行全量比对."""
        self.service._ensure_v5_tables()
        link = self.service.resolve_active_link(payload.get("link_id"))
        link_id = link["link_id"]

        raw_keys = payload.get("table_keys")
        if isinstance(raw_keys, list) and raw_keys:
            table_keys = [clean_identifier_input(str(k)).lower() for k in raw_keys if str(k).strip()]
        elif payload.get("std_table_key"):
            table_keys = [clean_identifier_input(str(payload["std_table_key"])).lower()]
        else:
            # 默认取当前链路下全部表对
            table_keys = [
                str(t.get("std_table_key") or "").lower()
                for t in self.service.list_link_pairs(link_id)
                if t.get("std_table_key")
            ]

        if not table_keys:
            raise ValueError("请先选择至少一对需要核对的映射表")

        engine_mode = str(payload.get("engine_mode") or "auto").strip().lower()
        if engine_mode not in ("auto", "aggregate_only", "streaming", "bucketed"):
            engine_mode = "auto"

        base_wl = link.get("whitelist") or {}
        req_wl = payload.get("whitelist") if isinstance(payload.get("whitelist"), dict) else {}
        eff_wl = WhitelistConfig.from_dict({**base_wl, **req_wl})

        params = dict(link.get("default_params") or {})
        if isinstance(payload.get("params"), dict):
            params.update(payload["params"])

        filter_sql = str(
            payload["filter_sql"] if "filter_sql" in payload else (link.get("default_filter_sql") or "")
        ).strip()
        source_filter_sql = str(payload.get("source_filter_sql") or "").strip()
        target_filter_sql = str(payload.get("target_filter_sql") or "").strip()

        streaming_threshold = max(
            100,
            min(5_000_000, int(payload.get("streaming_threshold") or DEFAULT_STREAMING_THRESHOLD)),
        )
        diff_sample_limit = max(
            10,
            min(MAX_DIFF_SAMPLE_LIMIT, int(payload.get("diff_sample_limit") or DEFAULT_DIFF_SAMPLE_LIMIT)),
        )
        timeout_sec = max(
            10,
            min(600, int(payload.get("timeout_sec") or DEFAULT_QUERY_TIMEOUT_SEC)),
        )
        bucket_count = max(
            4,
            min(128, int(payload.get("bucket_count") or DEFAULT_BUCKET_COUNT)),
        )
        key_overrides = payload.get("key_columns_by_table") if isinstance(payload.get("key_columns_by_table"), dict) else {}
        if isinstance(payload.get("key_columns"), list) and len(table_keys) == 1:
            key_overrides = {**key_overrides, table_keys[0]: payload["key_columns"]}

        # 预校验表对存在性并构建初始 items
        prepared_specs: List[Dict[str, Any]] = []
        for tk in table_keys:
            tb = self.ctx.store.get_cross_table_binding(tk)
            if not tb:
                raise ValueError(f"找不到映射表对 `{tk}`")
            s_ref = f"{tb.get('source_schema') or ''}.{tb.get('source_table') or ''}".strip(".")
            t_ref = f"{tb.get('target_schema') or ''}.{tb.get('target_table') or ''}".strip(".")
            prepared_specs.append({"table_key": tk, "binding": tb, "source_ref": s_ref, "target_ref": t_ref})

        run_id = f"rec_{uuid.uuid4().hex[:14]}"
        batch_code = _make_batch_code()
        now = _now_str()

        with self.ctx.store.module_db(scope="private") as conn:
            conn.execute(
                """
                INSERT INTO cmp_reconcile_runs (
                    run_id, batch_code, link_id, link_name, status, engine_mode,
                    params_json, whitelist_json, filter_sql, source_filter_sql, target_filter_sql,
                    total_tables, completed_tables, passed_tables, diff_tables, failed_tables,
                    progress_pct, current_stage, current_table, created_at
                ) VALUES (?, ?, ?, ?, 'running', ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, 2.0, '初始化核对任务', '', ?)
                """,
                (
                    run_id,
                    batch_code,
                    link_id,
                    link.get("name") or "默认链路",
                    engine_mode,
                    json.dumps(params, ensure_ascii=False),
                    json.dumps(eff_wl.to_dict(), ensure_ascii=False),
                    filter_sql,
                    source_filter_sql,
                    target_filter_sql,
                    len(prepared_specs),
                    now,
                ),
            )
            for sp in prepared_specs:
                conn.execute(
                    """
                    INSERT INTO cmp_reconcile_items (
                        run_id, std_table_key, source_ref, target_ref, status, updated_at
                    ) VALUES (?, ?, ?, ?, 'pending', ?)
                    """,
                    (run_id, sp["table_key"], sp["source_ref"], sp["target_ref"], now),
                )

        run_ctx = {
            "run_id": run_id,
            "batch_code": batch_code,
            "link": link,
            "specs": prepared_specs,
            "engine_mode": engine_mode,
            "whitelist": eff_wl,
            "params": params,
            "filter_sql": filter_sql,
            "source_filter_sql": source_filter_sql,
            "target_filter_sql": target_filter_sql,
            "streaming_threshold": streaming_threshold,
            "diff_sample_limit": diff_sample_limit,
            "timeout_sec": timeout_sec,
            "bucket_count": bucket_count,
            "key_overrides": key_overrides,
        }

        cancel_ev = self.hub.register(
            run_id,
            title=f"全量核对 · {link.get('name') or '默认链路'} ({len(prepared_specs)} 表)",
            stage="初始化核对任务",
        )
        if sync:
            self._worker(run_ctx, cancel_ev)
            return {"ok": True, "run": self.service.get_reconcile_run(run_id)}

        thr = threading.Thread(
            target=self._worker,
            args=(run_ctx, cancel_ev),
            name=f"cmp_rec_{run_id[:10]}",
            daemon=True,
        )
        thr.start()
        return {"ok": True, "run_id": run_id, "batch_code": batch_code, "run": self.service.get_reconcile_run(run_id)}

    def cancel_run(self, run_id: str) -> Dict[str, Any]:
        run_rec = self.service.get_reconcile_run(run_id, include_items=False)
        if not run_rec:
            raise KeyError("未找到指定的核对任务")
        active = self.hub.request_cancel(run_id)
        if not active and run_rec.get("status") == "running":
            with self.ctx.store.module_db(scope="private") as conn:
                conn.execute(
                    "UPDATE cmp_reconcile_runs SET status = 'cancelled', current_stage = '已停止', finished_at = ? WHERE run_id = ?",
                    (_now_str(), run_id),
                )
            self.hub.publish(run_id, {"type": "run_cancelled", "run_id": run_id})
            self.hub.notify_close(run_id)
        return {"ok": True, "run": self.service.get_reconcile_run(run_id)}

    def _emit_run_progress(
        self,
        run_id: str,
        *,
        progress_pct: float,
        stage: str,
        table: str = "",
        detail: str = "",
        completed_tables: int = 0,
        total_tables: int = 1,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        pct = round(max(0.0, min(100.0, float(progress_pct))), 1)
        with self.ctx.store.module_db(scope="private") as conn:
            conn.execute(
                """
                UPDATE cmp_reconcile_runs
                SET progress_pct = ?, current_stage = ?, current_table = ?, completed_tables = ?
                WHERE run_id = ?
                """,
                (pct, stage[:120], table[:160], int(completed_tables), run_id),
            )
        payload = {
            "type": "run_progress",
            "run_id": run_id,
            "progress_pct": pct,
            "stage": stage,
            "table": table,
            "detail": detail,
            "completed_tables": completed_tables,
            "total_tables": total_tables,
        }
        if extra:
            payload.update(extra)
        self.hub.update_meta(run_id, stage=stage, detail=detail or table, percent=pct)
        self.hub.publish(run_id, payload)

    def _save_item(self, run_id: str, std_table_key: str, data: Dict[str, Any]) -> None:
        with self.ctx.store.module_db(scope="private") as conn:
            conn.execute(
                """
                UPDATE cmp_reconcile_items
                SET status = ?, engine_used = ?, key_columns_json = ?,
                    row_count_source = ?, row_count_target = ?,
                    matched_rows = ?, only_in_source_count = ?, only_in_target_count = ?,
                    value_diff_rows = ?, dup_key_source = ?, dup_key_target = ?,
                    exempt_cell_count = ?, exempt_by_rule_json = ?,
                    col_stats_json = ?, diff_samples_json = ?,
                    bucket_summary_json = ?, sql_evidence_json = ?,
                    error_message = ?, elapsed_ms = ?, updated_at = ?
                WHERE run_id = ? AND std_table_key = ?
                """,
                (
                    str(data.get("status") or "failed"),
                    str(data.get("engine_used") or ""),
                    json.dumps(data.get("key_columns") or [], ensure_ascii=False),
                    int(data.get("row_count_source") or 0),
                    int(data.get("row_count_target") or 0),
                    int(data.get("matched_rows") or 0),
                    int(data.get("only_in_source_count") or 0),
                    int(data.get("only_in_target_count") or 0),
                    int(data.get("value_diff_rows") or 0),
                    int(data.get("dup_key_source") or 0),
                    int(data.get("dup_key_target") or 0),
                    int(data.get("exempt_cell_count") or 0),
                    json.dumps(data.get("exempt_by_rule") or {}, ensure_ascii=False),
                    json.dumps(data.get("col_stats") or [], ensure_ascii=False),
                    json.dumps(data.get("diff_samples") or [], ensure_ascii=False),
                    json.dumps(data.get("bucket_summary") or {}, ensure_ascii=False),
                    json.dumps(data.get("sql_evidence") or {}, ensure_ascii=False),
                    str(data.get("error_message") or "")[:1000],
                    round(float(data.get("elapsed_ms") or 0.0), 2),
                    _now_str(),
                    run_id,
                    std_table_key,
                ),
            )
        self.hub.publish(
            run_id,
            {
                "type": "item_updated",
                "run_id": run_id,
                "std_table_key": std_table_key,
                "status": data.get("status"),
                "row_count_source": int(data.get("row_count_source") or 0),
                "row_count_target": int(data.get("row_count_target") or 0),
                "only_in_source_count": int(data.get("only_in_source_count") or 0),
                "only_in_target_count": int(data.get("only_in_target_count") or 0),
                "value_diff_rows": int(data.get("value_diff_rows") or 0),
                "exempt_cell_count": int(data.get("exempt_cell_count") or 0),
                "engine_used": str(data.get("engine_used") or ""),
                "elapsed_ms": round(float(data.get("elapsed_ms") or 0.0), 1),
                "error_message": str(data.get("error_message") or "")[:240],
            },
        )

    def _worker(self, run_ctx: Dict[str, Any], cancel_ev: threading.Event) -> None:
        run_id = run_ctx["run_id"]
        self.hub.update_meta(run_id, thread_ident=threading.get_ident())
        specs = run_ctx["specs"]
        total_tables = len(specs)
        t_run0 = time.perf_counter()

        passed_tables = 0
        diff_tables = 0
        failed_tables = 0
        total_rows_source = 0
        total_rows_target = 0
        total_diff_rows = 0
        total_exempt_cells = 0
        completed_tables = 0
        digest_parts: List[Dict[str, Any]] = []

        try:
            for idx, sp in enumerate(specs):
                if cancel_ev.is_set():
                    break
                tk = sp["table_key"]
                t_label = sp["target_ref"] or sp["source_ref"] or tk
                base_pct = (idx / max(1, total_tables)) * 95.0
                span_pct = 95.0 / max(1, total_tables)

                with self.ctx.store.module_db(scope="private") as conn:
                    conn.execute(
                        "UPDATE cmp_reconcile_items SET status = 'running', updated_at = ? WHERE run_id = ? AND std_table_key = ?",
                        (_now_str(), run_id, tk),
                    )
                self._emit_run_progress(
                    run_id,
                    progress_pct=base_pct + 2.0,
                    stage="准备表对映射",
                    table=t_label,
                    detail=f"正在核对第 {idx + 1}/{total_tables} 张表 {t_label}",
                    completed_tables=completed_tables,
                    total_tables=total_tables,
                )

                def _sub_progress(frac: float, stage_name: str, detail_txt: str = "") -> None:
                    self._emit_run_progress(
                        run_id,
                        progress_pct=base_pct + max(0.0, min(0.98, frac)) * span_pct,
                        stage=stage_name,
                        table=t_label,
                        detail=detail_txt,
                        completed_tables=completed_tables,
                        total_tables=total_tables,
                    )

                item_res = self._reconcile_single_table(
                    run_ctx=run_ctx,
                    spec=sp,
                    cancel_ev=cancel_ev,
                    on_sub_progress=_sub_progress,
                )

                if cancel_ev.is_set() and item_res.get("status") == "cancelled":
                    self._save_item(run_id, tk, item_res)
                    break

                self._save_item(run_id, tk, item_res)
                completed_tables += 1
                st = item_res.get("status")
                if st == "matched":
                    passed_tables += 1
                elif st == "diff":
                    diff_tables += 1
                else:
                    failed_tables += 1

                total_rows_source += int(item_res.get("row_count_source") or 0)
                total_rows_target += int(item_res.get("row_count_target") or 0)
                item_diff_cnt = (
                    int(item_res.get("only_in_source_count") or 0)
                    + int(item_res.get("only_in_target_count") or 0)
                    + int(item_res.get("value_diff_rows") or 0)
                )
                total_diff_rows += item_diff_cnt
                total_exempt_cells += int(item_res.get("exempt_cell_count") or 0)
                digest_parts.append(
                    {
                        "table_key": tk,
                        "status": st,
                        "src_rows": int(item_res.get("row_count_source") or 0),
                        "tgt_rows": int(item_res.get("row_count_target") or 0),
                        "diff_rows": item_diff_cnt,
                        "exempt_cells": int(item_res.get("exempt_cell_count") or 0),
                    }
                )

            elapsed_ms = round((time.perf_counter() - t_run0) * 1000.0, 2)
            if cancel_ev.is_set():
                final_status = "cancelled"
                final_stage = "已手动停止"
            elif failed_tables > 0 and passed_tables == 0 and diff_tables == 0:
                final_status = "failed"
                final_stage = "核对执行失败"
            elif diff_tables > 0 or failed_tables > 0:
                final_status = "diff"
                final_stage = "核对完成（存在差异或异常）"
            else:
                final_status = "matched"
                final_stage = "全量核对一致"

            total_ref_rows = max(total_rows_source, total_rows_target)
            match_rate = (
                100.0
                if total_ref_rows == 0 and final_status == "matched"
                else (
                    round(max(0.0, (total_ref_rows - total_diff_rows) / max(1, total_ref_rows) * 100.0), 4)
                    if total_ref_rows > 0
                    else 0.0
                )
            )
            summary_obj = {
                "batch_code": run_ctx["batch_code"],
                "link_name": run_ctx["link"].get("name") or "",
                "engine_mode": run_ctx["engine_mode"],
                "match_rate_pct": match_rate,
                "tables": digest_parts,
            }
            sha_digest = hashlib.sha256(
                json.dumps(summary_obj, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest()

            with self.ctx.store.module_db(scope="private") as conn:
                conn.execute(
                    """
                    UPDATE cmp_reconcile_runs
                    SET status = ?, completed_tables = ?, passed_tables = ?, diff_tables = ?, failed_tables = ?,
                        total_rows_source = ?, total_rows_target = ?, total_diff_rows = ?, total_exempt_cells = ?,
                        progress_pct = ?, current_stage = ?, current_table = '',
                        elapsed_ms = ?, sha256_digest = ?, summary_json = ?, finished_at = ?
                    WHERE run_id = ?
                    """,
                    (
                        final_status,
                        completed_tables,
                        passed_tables,
                        diff_tables,
                        failed_tables,
                        total_rows_source,
                        total_rows_target,
                        total_diff_rows,
                        total_exempt_cells,
                        100.0 if final_status != "cancelled" else round(completed_tables / max(1, total_tables) * 100.0, 1),
                        final_stage,
                        elapsed_ms,
                        sha_digest,
                        json.dumps(summary_obj, ensure_ascii=False),
                        _now_str(),
                        run_id,
                    ),
                )

            ev_type = "run_cancelled" if final_status == "cancelled" else "run_completed"
            self.hub.publish(
                run_id,
                {
                    "type": ev_type,
                    "run_id": run_id,
                    "status": final_status,
                    "elapsed_ms": elapsed_ms,
                    "sha256_digest": sha_digest,
                    "run": self.service.get_reconcile_run(run_id),
                },
            )
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - t_run0) * 1000.0, 2)
            with self.ctx.store.module_db(scope="private") as conn:
                conn.execute(
                    """
                    UPDATE cmp_reconcile_runs
                    SET status = 'failed', current_stage = '核对异常终止',
                        error_message = ?, elapsed_ms = ?, finished_at = ?
                    WHERE run_id = ?
                    """,
                    (str(exc)[:800], elapsed_ms, _now_str(), run_id),
                )
            self.hub.publish(
                run_id,
                {"type": "run_failed", "run_id": run_id, "error": str(exc)[:500]},
            )
        finally:
            self.hub.notify_close(run_id)
            self.hub.unregister(run_id)

    def _reconcile_single_table(
        self,
        *,
        run_ctx: Dict[str, Any],
        spec: Dict[str, Any],
        cancel_ev: threading.Event,
        on_sub_progress: Callable[[float, str, str], None],
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        tk = spec["table_key"]
        tb = spec["binding"]
        link = run_ctx["link"]
        sql_evidence: Dict[str, Any] = {}

        try:
            src_cid = str(tb.get("source_connection_id") or link.get("source_connection_id") or "")
            tgt_cid = str(tb.get("target_connection_id") or link.get("target_connection_id") or "")
            if not src_cid or not tgt_cid:
                raise ValueError("当前表对或链路尚未配置完整的来源库与目标库连接")

            src_prof = self.ctx.connection_hub.require_profile(src_cid)
            tgt_prof = self.ctx.connection_hub.require_profile(tgt_cid)

            src_schema = str(tb.get("source_schema") or link.get("default_source_schema") or src_prof.effective_default_schema())
            src_table = str(tb.get("source_table") or tb.get("std_table_name") or "")
            tgt_schema = str(tb.get("target_schema") or link.get("default_target_schema") or tgt_prof.effective_default_schema())
            tgt_table = str(tb.get("target_table") or tb.get("std_table_name") or "")
            if not src_table or not tgt_table:
                raise ValueError("来源表名或目标表名为空，无法发起数据核对")

            on_sub_progress(0.06, "解析映射与元数据", f"正在校验 {src_schema}.{src_table} ↔ {tgt_schema}.{tgt_table} 列映射...")

            # 加载并合并白名单（链路级 -> 单表覆盖 -> 本次任务覆盖）
            tbl_wl_ovr = parse_json_safe(tb.get("whitelist_override_json"), {})
            merged_wl_dict = {
                **(tbl_wl_ovr if isinstance(tbl_wl_ovr, dict) else {}),
                **run_ctx["whitelist"].to_dict(),
            }
            wl_cfg = WhitelistConfig.from_dict(merged_wl_dict)

            # 读取两端表结构元数据（辅助识别数值列与自动主键）
            src_meta = self.ctx.metadata_hub.get_table_metadata(src_cid, src_schema, src_table, force_refresh=False)
            tgt_meta = self.ctx.metadata_hub.get_table_metadata(tgt_cid, tgt_schema, tgt_table, force_refresh=False)
            if not src_meta.exists:
                raise ValueError(f"来源库 [{src_prof.name}] 中不存在表 `{src_schema}.{src_table}`")
            if not tgt_meta.exists:
                raise ValueError(f"目标库 [{tgt_prof.name}] 中不存在表 `{tgt_schema}.{tgt_table}`")

            src_type_by_col = {
                clean_identifier_input(c.column_name).lower(): str(c.data_type or "")
                for c in src_meta.columns
            }
            tgt_type_by_col = {
                clean_identifier_input(c.column_name).lower(): str(c.data_type or "")
                for c in tgt_meta.columns
            }

            # 解析有效字段映射对（剔除多源非主源表字段与已忽略列）
            saved_cols = self.ctx.store.list_cross_columns(tk)
            active_pairs: List[Dict[str, Any]] = []
            ignored_set = {c.lower() for c in wl_cfg.ignored_columns}
            skipped_multi_source = 0
            key_from_cols: List[str] = []

            if saved_cols:
                for sc in saved_cols:
                    s_col = clean_identifier_input(str(sc.get("bound_source_col") or ""))
                    t_col = clean_identifier_input(str(sc.get("bound_target_col") or ""))
                    if not s_col or not t_col:
                        continue
                    # 检查是否多源非主源表字段
                    ovr_tbl = clean_identifier_input(str(sc.get("source_table_override") or "")).lower()
                    if ovr_tbl and ovr_tbl != clean_identifier_input(src_table).lower():
                        skipped_multi_source += 1
                        continue
                    if int(sc.get("ignore_in_data_diff") or 0) == 1:
                        continue
                    if s_col.lower() in ignored_set or t_col.lower() in ignored_set:
                        continue
                    if s_col.lower() not in src_type_by_col or t_col.lower() not in tgt_type_by_col:
                        continue
                    col_ovr = parse_json_safe(sc.get("col_whitelist_json"), {})
                    if int(sc.get("is_key") or 0) == 1:
                        key_from_cols.append(s_col)
                    active_pairs.append(
                        {
                            "src_col": s_col,
                            "tgt_col": t_col,
                            "src_type": src_type_by_col.get(s_col.lower(), ""),
                            "tgt_type": tgt_type_by_col.get(t_col.lower(), ""),
                            "is_numeric": _is_numeric_type(src_type_by_col.get(s_col.lower(), ""))
                            and _is_numeric_type(tgt_type_by_col.get(t_col.lower(), "")),
                            "col_override": col_ovr if isinstance(col_ovr, dict) else {},
                        }
                    )
            else:
                # 若尚未手工保存映射，则按同名列自动对齐
                for c in src_meta.columns:
                    cn = clean_identifier_input(c.column_name)
                    if cn.lower() in tgt_type_by_col and cn.lower() not in ignored_set:
                        active_pairs.append(
                            {
                                "src_col": cn,
                                "tgt_col": cn,
                                "src_type": c.data_type or "",
                                "tgt_type": tgt_type_by_col.get(cn.lower(), ""),
                                "is_numeric": _is_numeric_type(c.data_type or "")
                                and _is_numeric_type(tgt_type_by_col.get(cn.lower(), "")),
                                "col_override": {},
                            }
                        )

            if not active_pairs:
                raise ValueError("该表对没有可用于数据核对的有效已配对字段（请先在「映射与结构」中配对字段）")

            src_to_tgt_map = {p["src_col"].lower(): p["tgt_col"] for p in active_pairs}
            tgt_to_src_map = {p["tgt_col"].lower(): p["src_col"] for p in active_pairs}

            # 解析对齐键（优先级：请求指定 > 表对配置 > 列标记 is_key > 元数据 PK/UK）
            raw_keys = run_ctx["key_overrides"].get(tk)
            if not raw_keys:
                raw_keys = parse_json_safe(tb.get("key_columns_json"), [])
            if not raw_keys and key_from_cols:
                raw_keys = key_from_cols
            if not raw_keys:
                auto_pks = list(src_meta.primary_keys or [])
                if not auto_pks and src_meta.unique_keys:
                    auto_pks = list(src_meta.unique_keys[0])
                raw_keys = [k for k in auto_pks if clean_identifier_input(k).lower() in src_to_tgt_map]

            key_pair_indices: List[int] = []
            resolved_key_labels: List[str] = []
            for rk in raw_keys or []:
                rk_l = clean_identifier_input(str(rk)).lower()
                if not rk_l:
                    continue
                found_idx = -1
                for i, p in enumerate(active_pairs):
                    if p["src_col"].lower() == rk_l or p["tgt_col"].lower() == rk_l:
                        found_idx = i
                        break
                if found_idx != -1 and found_idx not in key_pair_indices:
                    key_pair_indices.append(found_idx)
                    resolved_key_labels.append(active_pairs[found_idx]["src_col"])

            # 解析双轨过滤条件（支持 ${param} 渲染与统一条件自动列名翻译）
            eff_uni_tpl = run_ctx["filter_sql"] or str(tb.get("filter_sql") or "")
            eff_src_tpl = run_ctx["source_filter_sql"] or str(tb.get("source_filter_sql") or "")
            eff_tgt_tpl = run_ctx["target_filter_sql"] or str(tb.get("target_filter_sql") or "")

            src_where = render_filter_sql(eff_src_tpl or eff_uni_tpl, run_ctx["params"])
            if eff_tgt_tpl:
                tgt_where = render_filter_sql(eff_tgt_tpl, run_ctx["params"])
            else:
                tgt_uni = render_filter_sql(eff_uni_tpl, run_ctx["params"])
                tgt_where = translate_unified_filter(tgt_uni, src_to_tgt_map)

            src_tbl_ref = _format_table_ref(src_schema, src_table, src_prof.db_type)
            tgt_tbl_ref = _format_table_ref(tgt_schema, tgt_table, tgt_prof.db_type)

            # =================================================================
            # Phase 1: 库内下推聚合初筛（并行执行 A / B）
            # =================================================================
            on_sub_progress(0.16, "库内聚合初筛", f"正在并行统计 {src_table} 与 {tgt_table} 行数及列级聚合指纹...")
            src_agg_sql = self._build_aggregate_sql(src_tbl_ref, [p["src_col"] for p in active_pairs], active_pairs, src_prof.db_type, src_where)
            tgt_agg_sql = self._build_aggregate_sql(tgt_tbl_ref, [p["tgt_col"] for p in active_pairs], active_pairs, tgt_prof.db_type, tgt_where)
            sql_evidence["source_aggregate_sql"] = src_agg_sql
            sql_evidence["target_aggregate_sql"] = tgt_agg_sql
            sql_evidence["skipped_multi_source_cols"] = skipped_multi_source

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                f_src = pool.submit(
                    self.ctx.query_engine.execute_readonly_aggregate,
                    src_cid,
                    src_agg_sql,
                    timeout_sec=run_ctx["timeout_sec"],
                    max_rows=5,
                    cancel_event=cancel_ev,
                )
                f_tgt = pool.submit(
                    self.ctx.query_engine.execute_readonly_aggregate,
                    tgt_cid,
                    tgt_agg_sql,
                    timeout_sec=run_ctx["timeout_sec"],
                    max_rows=5,
                    cancel_event=cancel_ev,
                )
                _, src_agg_rows = f_src.result()
                _, tgt_agg_rows = f_tgt.result()

            if cancel_ev.is_set():
                return {"status": "cancelled", "elapsed_ms": (time.perf_counter() - t0) * 1000.0}

            src_agg_vec = src_agg_rows[0] if src_agg_rows else [0]
            tgt_agg_vec = tgt_agg_rows[0] if tgt_agg_rows else [0]
            row_count_source = int(src_agg_vec[0] or 0)
            row_count_target = int(tgt_agg_vec[0] or 0)

            col_stats, agg_all_match = self._parse_aggregate_stats(
                active_pairs, src_agg_vec, tgt_agg_vec, wl_cfg
            )

            # 若仅聚合快检，或双方均 0 行，直接收口
            engine_mode = run_ctx["engine_mode"]
            if row_count_source == 0 and row_count_target == 0:
                return {
                    "status": "matched",
                    "engine_used": "aggregate_fast_empty",
                    "key_columns": resolved_key_labels,
                    "row_count_source": 0,
                    "row_count_target": 0,
                    "matched_rows": 0,
                    "only_in_source_count": 0,
                    "only_in_target_count": 0,
                    "value_diff_rows": 0,
                    "dup_key_source": 0,
                    "dup_key_target": 0,
                    "exempt_cell_count": 0,
                    "exempt_by_rule": {},
                    "col_stats": col_stats,
                    "diff_samples": [],
                    "bucket_summary": {},
                    "sql_evidence": sql_evidence,
                    "elapsed_ms": (time.perf_counter() - t0) * 1000.0,
                }

            if engine_mode == "aggregate_only":
                row_diff = abs(row_count_source - row_count_target)
                is_ok = (row_count_source == row_count_target) and agg_all_match
                return {
                    "status": "matched" if is_ok else "diff",
                    "engine_used": "aggregate_only",
                    "key_columns": resolved_key_labels,
                    "row_count_source": row_count_source,
                    "row_count_target": row_count_target,
                    "matched_rows": min(row_count_source, row_count_target) if is_ok else 0,
                    "only_in_source_count": max(0, row_count_source - row_count_target),
                    "only_in_target_count": max(0, row_count_target - row_count_source),
                    "value_diff_rows": 0 if is_ok else (0 if row_diff > 0 else 1),
                    "dup_key_source": 0,
                    "dup_key_target": 0,
                    "exempt_cell_count": 0,
                    "exempt_by_rule": {},
                    "col_stats": col_stats,
                    "diff_samples": [],
                    "bucket_summary": {},
                    "sql_evidence": sql_evidence,
                    "elapsed_ms": (time.perf_counter() - t0) * 1000.0,
                }

            # =================================================================
            # Phase 2: 自适应选择 流式临时索引精确比对 vs 跨方言主键区间分桶下钻
            # =================================================================
            max_rows = max(row_count_source, row_count_target)
            use_bucketed = (
                engine_mode == "bucketed"
                or (engine_mode == "auto" and max_rows > run_ctx["streaming_threshold"])
            ) and bool(key_pair_indices)

            if use_bucketed:
                diff_out = self._run_bucketed_reconcile(
                    src_prof=src_prof,
                    tgt_prof=tgt_prof,
                    src_tbl_ref=src_tbl_ref,
                    tgt_tbl_ref=tgt_tbl_ref,
                    active_pairs=active_pairs,
                    key_pair_indices=key_pair_indices,
                    src_where=src_where,
                    tgt_where=tgt_where,
                    wl_cfg=wl_cfg,
                    col_stats=col_stats,
                    bucket_count=run_ctx["bucket_count"],
                    sample_limit=run_ctx["diff_sample_limit"],
                    timeout_sec=run_ctx["timeout_sec"],
                    cancel_ev=cancel_ev,
                    on_sub_progress=on_sub_progress,
                    sql_evidence=sql_evidence,
                )
            else:
                diff_out = self._run_streaming_indexed_diff(
                    src_prof=src_prof,
                    tgt_prof=tgt_prof,
                    src_tbl_ref=src_tbl_ref,
                    tgt_tbl_ref=tgt_tbl_ref,
                    active_pairs=active_pairs,
                    key_pair_indices=key_pair_indices,
                    src_where=src_where,
                    tgt_where=tgt_where,
                    wl_cfg=wl_cfg,
                    col_stats=col_stats,
                    row_count_source=row_count_source,
                    row_count_target=row_count_target,
                    sample_limit=run_ctx["diff_sample_limit"],
                    timeout_sec=run_ctx["timeout_sec"],
                    cancel_ev=cancel_ev,
                    on_sub_progress=on_sub_progress,
                    sql_evidence=sql_evidence,
                )

            if cancel_ev.is_set() and diff_out.get("cancelled"):
                return {"status": "cancelled", "elapsed_ms": (time.perf_counter() - t0) * 1000.0}

            has_any_diff = (
                int(diff_out.get("only_in_source_count") or 0) > 0
                or int(diff_out.get("only_in_target_count") or 0) > 0
                or int(diff_out.get("value_diff_rows") or 0) > 0
                or int(diff_out.get("dup_key_source") or 0) > 0
                or int(diff_out.get("dup_key_target") or 0) > 0
            )
            return {
                "status": "diff" if has_any_diff else "matched",
                "engine_used": diff_out.get("engine_used") or "streaming_indexed",
                "key_columns": resolved_key_labels,
                "row_count_source": row_count_source,
                "row_count_target": row_count_target,
                "matched_rows": int(diff_out.get("matched_rows") or 0),
                "only_in_source_count": int(diff_out.get("only_in_source_count") or 0),
                "only_in_target_count": int(diff_out.get("only_in_target_count") or 0),
                "value_diff_rows": int(diff_out.get("value_diff_rows") or 0),
                "dup_key_source": int(diff_out.get("dup_key_source") or 0),
                "dup_key_target": int(diff_out.get("dup_key_target") or 0),
                "exempt_cell_count": int(diff_out.get("exempt_cell_count") or 0),
                "exempt_by_rule": diff_out.get("exempt_by_rule") or {},
                "col_stats": col_stats,
                "diff_samples": diff_out.get("diff_samples") or [],
                "bucket_summary": diff_out.get("bucket_summary") or {},
                "sql_evidence": sql_evidence,
                "elapsed_ms": (time.perf_counter() - t0) * 1000.0,
            }
        except Exception as exc:
            return {
                "status": "failed",
                "engine_used": "error",
                "key_columns": [],
                "row_count_source": 0,
                "row_count_target": 0,
                "matched_rows": 0,
                "only_in_source_count": 0,
                "only_in_target_count": 0,
                "value_diff_rows": 0,
                "dup_key_source": 0,
                "dup_key_target": 0,
                "exempt_cell_count": 0,
                "exempt_by_rule": {},
                "col_stats": [],
                "diff_samples": [],
                "bucket_summary": {},
                "sql_evidence": sql_evidence,
                "error_message": str(exc),
                "elapsed_ms": (time.perf_counter() - t0) * 1000.0,
            }

    @staticmethod
    def _build_aggregate_sql(
        table_ref: str,
        col_names: List[str],
        active_pairs: List[Dict[str, Any]],
        db_type: str,
        where_sql: str,
    ) -> str:
        exprs = ["COUNT(*) AS _cnt"]
        # 限制单条聚合 SQL 覆盖前 40 列防超长表达式（全量逐行仍会核对全部列）
        for idx, (cn, pair) in enumerate(zip(col_names[:40], active_pairs[:40])):
            q_col = quote_dialect_ident(cn, db_type)
            exprs.append(f"SUM(CASE WHEN {q_col} IS NOT NULL THEN 1 ELSE 0 END) AS _nn_{idx}")
            if pair.get("is_numeric"):
                exprs.append(f"SUM({q_col}) AS _sum_{idx}")
                exprs.append(f"MIN({q_col}) AS _min_{idx}")
                exprs.append(f"MAX({q_col}) AS _max_{idx}")
            else:
                exprs.append(f"MIN({q_col}) AS _min_{idx}")
                exprs.append(f"MAX({q_col}) AS _max_{idx}")
        sql = f"SELECT {', '.join(exprs)} FROM {table_ref}"
        if where_sql:
            sql += f" WHERE {where_sql}"
        return sql

    @staticmethod
    def _parse_aggregate_stats(
        active_pairs: List[Dict[str, Any]],
        src_vec: Sequence[Any],
        tgt_vec: Sequence[Any],
        wl_cfg: WhitelistConfig,
    ) -> Tuple[List[Dict[str, Any]], bool]:
        stats: List[Dict[str, Any]] = []
        all_match = True
        pos = 1
        for idx, pair in enumerate(active_pairs):
            if idx < 40 and pos < len(src_vec) and pos < len(tgt_vec):
                s_nn = int(src_vec[pos] or 0)
                t_nn = int(tgt_vec[pos] or 0)
                pos += 1
                s_sum = t_sum = None
                if pair.get("is_numeric"):
                    s_sum = src_vec[pos] if pos < len(src_vec) else None
                    t_sum = tgt_vec[pos] if pos < len(tgt_vec) else None
                    pos += 1
                s_min = src_vec[pos] if pos < len(src_vec) else None
                t_min = tgt_vec[pos] if pos < len(tgt_vec) else None
                pos += 1
                s_max = src_vec[pos] if pos < len(src_vec) else None
                t_max = tgt_vec[pos] if pos < len(tgt_vec) else None
                pos += 1

                sum_eq = True
                if pair.get("is_numeric"):
                    sum_eq, _ = values_equal(s_sum, t_sum, col_name=pair["src_col"], config=wl_cfg, col_override=pair["col_override"])
                min_eq, _ = values_equal(s_min, t_min, col_name=pair["src_col"], config=wl_cfg, col_override=pair["col_override"])
                max_eq, _ = values_equal(s_max, t_max, col_name=pair["src_col"], config=wl_cfg, col_override=pair["col_override"])
                nn_eq = s_nn == t_nn
                # 若启用空串↔NULL，字符串列非空数差异可能仅由空串转 NULL 引起，标记为待逐行确认而非硬错
                nn_soft = (not nn_eq) and wl_cfg.empty_string_as_null and (not pair.get("is_numeric"))
                col_ok = sum_eq and min_eq and max_eq and (nn_eq or nn_soft)
                if not col_ok:
                    all_match = False
                stats.append(
                    {
                        "source_col": pair["src_col"],
                        "target_col": pair["tgt_col"],
                        "is_numeric": bool(pair.get("is_numeric")),
                        "source_non_null": s_nn,
                        "target_non_null": t_nn,
                        "source_sum": serialize_raw_display(s_sum) if pair.get("is_numeric") else None,
                        "target_sum": serialize_raw_display(t_sum) if pair.get("is_numeric") else None,
                        "source_min": serialize_raw_display(s_min),
                        "target_min": serialize_raw_display(t_min),
                        "source_max": serialize_raw_display(s_max),
                        "target_max": serialize_raw_display(t_max),
                        "aggregate_match": col_ok,
                        "diff_count": 0,
                        "exempt_count": 0,
                    }
                )
            else:
                stats.append(
                    {
                        "source_col": pair["src_col"],
                        "target_col": pair["tgt_col"],
                        "is_numeric": bool(pair.get("is_numeric")),
                        "source_non_null": None,
                        "target_non_null": None,
                        "source_sum": None,
                        "target_sum": None,
                        "source_min": None,
                        "target_min": None,
                        "source_max": None,
                        "target_max": None,
                        "aggregate_match": True,
                        "diff_count": 0,
                        "exempt_count": 0,
                    }
                )
        return stats, all_match

    def _run_streaming_indexed_diff(
        self,
        *,
        src_prof: ConnectionProfile,
        tgt_prof: ConnectionProfile,
        src_tbl_ref: str,
        tgt_tbl_ref: str,
        active_pairs: List[Dict[str, Any]],
        key_pair_indices: List[int],
        src_where: str,
        tgt_where: str,
        wl_cfg: WhitelistConfig,
        col_stats: List[Dict[str, Any]],
        row_count_source: int,
        row_count_target: int,
        sample_limit: int,
        timeout_sec: int,
        cancel_ev: threading.Event,
        on_sub_progress: Callable[[float, str, str], None],
        sql_evidence: Dict[str, Any],
        engine_label_override: str = "",
    ) -> Dict[str, Any]:
        """零排序规则错位的临时 SQLite 索引流式精确逐行 Diff（支持有主键 & 无主键多重集）."""
        src_select = ", ".join(quote_dialect_ident(p["src_col"], src_prof.db_type) for p in active_pairs)
        tgt_select = ", ".join(quote_dialect_ident(p["tgt_col"], tgt_prof.db_type) for p in active_pairs)
        src_sql = f"SELECT {src_select} FROM {src_tbl_ref}" + (f" WHERE {src_where}" if src_where else "")
        tgt_sql = f"SELECT {tgt_select} FROM {tgt_tbl_ref}" + (f" WHERE {tgt_where}" if tgt_where else "")
        sql_evidence.setdefault("source_stream_sql", src_sql)
        sql_evidence.setdefault("target_stream_sql", tgt_sql)

        diff_samples: List[Dict[str, Any]] = []
        exempt_by_rule: Dict[str, int] = {}
        exempt_cell_count = 0
        matched_rows = 0
        only_in_source_count = 0
        only_in_target_count = 0
        value_diff_rows = 0
        dup_key_source = 0
        dup_key_target = 0

        with tempfile.TemporaryDirectory(prefix="dataog_reconcile_") as tmpdir:
            idx_path = os.path.join(tmpdir, "diff_index.db")
            lconn = sqlite3.connect(idx_path)
            try:
                lconn.execute("PRAGMA journal_mode = OFF;")
                lconn.execute("PRAGMA synchronous = OFF;")
                lconn.execute("PRAGMA temp_store = MEMORY;")
                lconn.execute("PRAGMA cache_size = -32000;")

                if key_pair_indices:
                    # ---------------------------------------------------------
                    # 有主键 / 业务对齐键模式
                    # ---------------------------------------------------------
                    lconn.execute(
                        """
                        CREATE TABLE src_rows (
                            key_hash TEXT PRIMARY KEY,
                            key_json TEXT NOT NULL,
                            raw_json TEXT NOT NULL,
                            matched INTEGER NOT NULL DEFAULT 0
                        );
                        """
                    )
                    src_loaded = 0
                    for _cols, batch in self.ctx.query_engine.iter_readonly_batches(
                        src_prof.connection_id,
                        src_sql,
                        batch_size=DEFAULT_BATCH_SIZE,
                        timeout_sec=timeout_sec,
                        cancel_event=cancel_ev,
                    ):
                        if cancel_ev.is_set():
                            return {"cancelled": True}
                        if not batch:
                            continue
                        to_ins: List[Tuple[str, str, str]] = []
                        seen_in_batch: Set[str] = set()
                        for row in batch:
                            key_tokens = [
                                canonical_cell_token(
                                    row[ki],
                                    col_name=active_pairs[ki]["src_col"],
                                    config=wl_cfg,
                                    col_override=active_pairs[ki]["col_override"],
                                )
                                for ki in key_pair_indices
                            ]
                            kh = _hash_tokens(key_tokens)
                            raw_disp = [serialize_raw_display(v) for v in row]
                            key_disp = {active_pairs[ki]["src_col"]: raw_disp[ki] for ki in key_pair_indices}
                            if kh in seen_in_batch:
                                dup_key_source += 1
                                if len(diff_samples) < sample_limit:
                                    diff_samples.append(
                                        {"kind": "dup_key_source", "key": key_disp, "source_row": raw_disp}
                                    )
                                continue
                            seen_in_batch.add(kh)
                            to_ins.append(
                                (
                                    kh,
                                    json.dumps(key_disp, ensure_ascii=False, separators=(",", ":")),
                                    json.dumps(raw_disp, ensure_ascii=False, separators=(",", ":")),
                                )
                            )
                        if to_ins:
                            lconn.execute("BEGIN")
                            for kh, kj, rj in to_ins:
                                cur = lconn.execute(
                                    "INSERT OR IGNORE INTO src_rows (key_hash, key_json, raw_json, matched) VALUES (?, ?, ?, 0)",
                                    (kh, kj, rj),
                                )
                                if cur.rowcount == 0:
                                    dup_key_source += 1
                                    if len(diff_samples) < sample_limit:
                                        diff_samples.append(
                                            {"kind": "dup_key_source", "key": json.loads(kj)}
                                        )
                            lconn.commit()
                        src_loaded += len(batch)
                        frac = 0.22 + 0.33 * min(1.0, src_loaded / max(1, row_count_source))
                        on_sub_progress(
                            frac,
                            "流式索引来源表",
                            f"已流式读取来源表 {src_loaded:,} / {max(src_loaded, row_count_source):,} 行",
                        )

                    tgt_loaded = 0
                    for _cols, batch in self.ctx.query_engine.iter_readonly_batches(
                        tgt_prof.connection_id,
                        tgt_sql,
                        batch_size=DEFAULT_BATCH_SIZE,
                        timeout_sec=timeout_sec,
                        cancel_event=cancel_ev,
                    ):
                        if cancel_ev.is_set():
                            return {"cancelled": True}
                        if not batch:
                            continue

                        # 先为本批 B 行计算 key_hash，分片批量查出对应 A 行
                        b_entries: List[Tuple[str, Dict[str, Any], List[Any], List[Any]]] = []
                        batch_hashes: List[str] = []
                        for row in batch:
                            key_tokens = [
                                canonical_cell_token(
                                    row[ki],
                                    col_name=active_pairs[ki]["src_col"],
                                    config=wl_cfg,
                                    col_override=active_pairs[ki]["col_override"],
                                )
                                for ki in key_pair_indices
                            ]
                            kh = _hash_tokens(key_tokens)
                            raw_disp = [serialize_raw_display(v) for v in row]
                            key_disp = {active_pairs[ki]["src_col"]: raw_disp[ki] for ki in key_pair_indices}
                            b_entries.append((kh, key_disp, list(row), raw_disp))
                            batch_hashes.append(kh)

                        src_lookup: Dict[str, Tuple[List[Any], int]] = {}
                        uniq_hashes = list(dict.fromkeys(batch_hashes))
                        for ci in range(0, len(uniq_hashes), 500):
                            chunk_h = uniq_hashes[ci : ci + 500]
                            ph = ",".join("?" for _ in chunk_h)
                            for r in lconn.execute(
                                f"SELECT key_hash, raw_json, matched FROM src_rows WHERE key_hash IN ({ph})",
                                chunk_h,
                            ).fetchall():
                                src_lookup[str(r[0])] = (json.loads(r[1]), int(r[2] or 0))

                        newly_matched: List[str] = []
                        matched_in_batch: Set[str] = set()
                        for kh, key_disp, raw_b_vals, raw_b_disp in b_entries:
                            hit = src_lookup.get(kh)
                            if hit is None:
                                only_in_target_count += 1
                                if len(diff_samples) < sample_limit:
                                    diff_samples.append(
                                        {
                                            "kind": "only_in_target",
                                            "key": key_disp,
                                            "target_row": {
                                                active_pairs[i]["tgt_col"]: raw_b_disp[i]
                                                for i in range(len(active_pairs))
                                            },
                                        }
                                    )
                                continue

                            raw_a_disp, already_matched = hit
                            if already_matched or kh in matched_in_batch:
                                dup_key_target += 1
                                if len(diff_samples) < sample_limit:
                                    diff_samples.append({"kind": "dup_key_target", "key": key_disp})
                                continue

                            matched_in_batch.add(kh)
                            newly_matched.append(kh)

                            col_diffs: List[Dict[str, Any]] = []
                            for col_i, pair in enumerate(active_pairs):
                                eq, reason = values_equal(
                                    raw_a_disp[col_i],
                                    raw_b_disp[col_i],
                                    col_name=pair["src_col"],
                                    config=wl_cfg,
                                    col_override=pair["col_override"],
                                )
                                if eq:
                                    if reason:
                                        exempt_cell_count += 1
                                        exempt_by_rule[reason] = exempt_by_rule.get(reason, 0) + 1
                                        if col_i < len(col_stats):
                                            col_stats[col_i]["exempt_count"] += 1
                                else:
                                    if col_i < len(col_stats):
                                        col_stats[col_i]["diff_count"] += 1
                                    col_diffs.append(
                                        {
                                            "source_col": pair["src_col"],
                                            "target_col": pair["tgt_col"],
                                            "source_val": raw_a_disp[col_i],
                                            "target_val": raw_b_disp[col_i],
                                        }
                                    )

                            if col_diffs:
                                value_diff_rows += 1
                                if len(diff_samples) < sample_limit:
                                    diff_samples.append(
                                        {
                                            "kind": "value_diff",
                                            "key": key_disp,
                                            "diffs": col_diffs,
                                        }
                                    )
                            else:
                                matched_rows += 1

                        if newly_matched:
                            lconn.execute("BEGIN")
                            for ci in range(0, len(newly_matched), 500):
                                chunk_m = newly_matched[ci : ci + 500]
                                ph = ",".join("?" for _ in chunk_m)
                                lconn.execute(
                                    f"UPDATE src_rows SET matched = 1 WHERE key_hash IN ({ph})",
                                    chunk_m,
                                )
                            lconn.commit()

                        tgt_loaded += len(batch)
                        frac = 0.56 + 0.36 * min(1.0, tgt_loaded / max(1, row_count_target))
                        on_sub_progress(
                            frac,
                            "流式比对目标表",
                            f"已逐行核对 {tgt_loaded:,} / {max(tgt_loaded, row_count_target):,} 行 · 差异 {value_diff_rows + only_in_target_count:,} 行",
                        )

                    # 扫描仅来源表存在（未匹配）行
                    only_in_source_count = int(
                        lconn.execute("SELECT COUNT(*) FROM src_rows WHERE matched = 0").fetchone()[0] or 0
                    )
                    if only_in_source_count > 0 and len(diff_samples) < sample_limit:
                        remain = sample_limit - len(diff_samples)
                        for r in lconn.execute(
                            "SELECT key_json, raw_json FROM src_rows WHERE matched = 0 LIMIT ?",
                            (remain,),
                        ).fetchall():
                            raw_a_disp = json.loads(r[1])
                            diff_samples.append(
                                {
                                    "kind": "only_in_source",
                                    "key": json.loads(r[0]),
                                    "source_row": {
                                        active_pairs[i]["src_col"]: raw_a_disp[i]
                                        for i in range(len(active_pairs))
                                    },
                                }
                            )
                else:
                    # ---------------------------------------------------------
                    # 无主键模式：全列归一化多重集精确频次比对
                    # ---------------------------------------------------------
                    lconn.execute(
                        """
                        CREATE TABLE multiset (
                            row_hash TEXT PRIMARY KEY,
                            count_a INTEGER NOT NULL DEFAULT 0,
                            count_b INTEGER NOT NULL DEFAULT 0,
                            sample_a_json TEXT NOT NULL DEFAULT '',
                            sample_b_json TEXT NOT NULL DEFAULT ''
                        );
                        """
                    )
                    src_loaded = 0
                    for _cols, batch in self.ctx.query_engine.iter_readonly_batches(
                        src_prof.connection_id,
                        src_sql,
                        batch_size=DEFAULT_BATCH_SIZE,
                        timeout_sec=timeout_sec,
                        cancel_event=cancel_ev,
                    ):
                        if cancel_ev.is_set():
                            return {"cancelled": True}
                        if not batch:
                            continue
                        lconn.execute("BEGIN")
                        for row in batch:
                            toks = [
                                canonical_cell_token(
                                    row[i],
                                    col_name=active_pairs[i]["src_col"],
                                    config=wl_cfg,
                                    col_override=active_pairs[i]["col_override"],
                                )
                                for i in range(len(active_pairs))
                            ]
                            rh = _hash_tokens(toks)
                            raw_map = {
                                active_pairs[i]["src_col"]: serialize_raw_display(row[i])
                                for i in range(len(active_pairs))
                            }
                            lconn.execute(
                                """
                                INSERT INTO multiset (row_hash, count_a, count_b, sample_a_json, sample_b_json)
                                VALUES (?, 1, 0, ?, '')
                                ON CONFLICT(row_hash) DO UPDATE SET count_a = count_a + 1
                                """,
                                (rh, json.dumps(raw_map, ensure_ascii=False, separators=(",", ":"))),
                            )
                        lconn.commit()
                        src_loaded += len(batch)
                        on_sub_progress(
                            0.22 + 0.33 * min(1.0, src_loaded / max(1, row_count_source)),
                            "无主键多重集索引 (来源)",
                            f"已扫描来源表 {src_loaded:,} 行",
                        )

                    tgt_loaded = 0
                    for _cols, batch in self.ctx.query_engine.iter_readonly_batches(
                        tgt_prof.connection_id,
                        tgt_sql,
                        batch_size=DEFAULT_BATCH_SIZE,
                        timeout_sec=timeout_sec,
                        cancel_event=cancel_ev,
                    ):
                        if cancel_ev.is_set():
                            return {"cancelled": True}
                        if not batch:
                            continue
                        lconn.execute("BEGIN")
                        for row in batch:
                            toks = [
                                canonical_cell_token(
                                    row[i],
                                    col_name=active_pairs[i]["src_col"],
                                    config=wl_cfg,
                                    col_override=active_pairs[i]["col_override"],
                                )
                                for i in range(len(active_pairs))
                            ]
                            rh = _hash_tokens(toks)
                            raw_map = {
                                active_pairs[i]["tgt_col"]: serialize_raw_display(row[i])
                                for i in range(len(active_pairs))
                            }
                            lconn.execute(
                                """
                                INSERT INTO multiset (row_hash, count_a, count_b, sample_a_json, sample_b_json)
                                VALUES (?, 0, 1, '', ?)
                                ON CONFLICT(row_hash) DO UPDATE SET
                                    count_b = count_b + 1,
                                    sample_b_json = CASE WHEN sample_b_json = '' THEN excluded.sample_b_json ELSE sample_b_json END
                                """,
                                (rh, json.dumps(raw_map, ensure_ascii=False, separators=(",", ":"))),
                            )
                        lconn.commit()
                        tgt_loaded += len(batch)
                        on_sub_progress(
                            0.56 + 0.36 * min(1.0, tgt_loaded / max(1, row_count_target)),
                            "无主键多重集比对 (目标)",
                            f"已扫描目标表 {tgt_loaded:,} 行",
                        )

                    agg = lconn.execute(
                        """
                        SELECT
                            COALESCE(SUM(MIN(count_a, count_b)), 0),
                            COALESCE(SUM(CASE WHEN count_a > count_b THEN count_a - count_b ELSE 0 END), 0),
                            COALESCE(SUM(CASE WHEN count_b > count_a THEN count_b - count_a ELSE 0 END), 0)
                        FROM multiset
                        """
                    ).fetchone()
                    matched_rows = int(agg[0] or 0)
                    only_in_source_count = int(agg[1] or 0)
                    only_in_target_count = int(agg[2] or 0)

                    for r in lconn.execute(
                        "SELECT count_a, count_b, sample_a_json, sample_b_json FROM multiset WHERE count_a != count_b LIMIT ?",
                        (sample_limit,),
                    ).fetchall():
                        ca, cb = int(r[0] or 0), int(r[1] or 0)
                        if ca > cb:
                            diff_samples.append(
                                {
                                    "kind": "only_in_source",
                                    "key": {"_multiset_diff": f"A:{ca} vs B:{cb}"},
                                    "source_row": json.loads(r[2]) if r[2] else {},
                                }
                            )
                        else:
                            diff_samples.append(
                                {
                                    "kind": "only_in_target",
                                    "key": {"_multiset_diff": f"A:{ca} vs B:{cb}"},
                                    "target_row": json.loads(r[3]) if r[3] else {},
                                }
                            )
            finally:
                lconn.close()

        return {
            "engine_used": engine_label_override
            or ("streaming_indexed_keyed" if key_pair_indices else "streaming_multiset_keyless"),
            "matched_rows": matched_rows,
            "only_in_source_count": only_in_source_count,
            "only_in_target_count": only_in_target_count,
            "value_diff_rows": value_diff_rows,
            "dup_key_source": dup_key_source,
            "dup_key_target": dup_key_target,
            "exempt_cell_count": exempt_cell_count,
            "exempt_by_rule": exempt_by_rule,
            "diff_samples": diff_samples,
            "bucket_summary": {},
        }

    def _run_bucketed_reconcile(
        self,
        *,
        src_prof: ConnectionProfile,
        tgt_prof: ConnectionProfile,
        src_tbl_ref: str,
        tgt_tbl_ref: str,
        active_pairs: List[Dict[str, Any]],
        key_pair_indices: List[int],
        src_where: str,
        tgt_where: str,
        wl_cfg: WhitelistConfig,
        col_stats: List[Dict[str, Any]],
        bucket_count: int,
        sample_limit: int,
        timeout_sec: int,
        cancel_ev: threading.Event,
        on_sub_progress: Callable[[float, str, str], None],
        sql_evidence: Dict[str, Any],
    ) -> Dict[str, Any]:
        """跨方言确定性主键区间分桶聚合定位 → 仅对存在差异的桶执行流式精确逐行下钻."""
        k0_idx = key_pair_indices[0]
        k0_pair = active_pairs[k0_idx]
        k0_src = k0_pair["src_col"]
        k0_tgt = k0_pair["tgt_col"]
        k0_is_num = bool(k0_pair.get("is_numeric"))
        q_k0_src = quote_dialect_ident(k0_src, src_prof.db_type)
        q_k0_tgt = quote_dialect_ident(k0_tgt, tgt_prof.db_type)

        on_sub_progress(0.24, "主键分位数切片", f"正在按主键 {k0_src} 切分 {bucket_count} 个跨方言确定性区间桶...")
        # 从来源表采样有序边界点以构造确定性区间（数值列按 MIN/MAX 均分或分位点；文本列按排序采样）
        boundaries: List[Any] = []
        if k0_is_num:
            mm_sql = f"SELECT MIN({q_k0_src}), MAX({q_k0_src}) FROM {src_tbl_ref}" + (f" WHERE {src_where}" if src_where else "")
            _, mm_rows = self.ctx.query_engine.execute_readonly_aggregate(
                src_prof.connection_id, mm_sql, timeout_sec=timeout_sec, max_rows=2, cancel_event=cancel_ev
            )
            if mm_rows and mm_rows[0][0] is not None and mm_rows[0][1] is not None:
                try:
                    d_min = decimal.Decimal(str(mm_rows[0][0]))
                    d_max = decimal.Decimal(str(mm_rows[0][1]))
                    if d_max > d_min:
                        step = (d_max - d_min) / decimal.Decimal(bucket_count)
                        seen_b: Set[str] = set()
                        for bi in range(1, bucket_count):
                            val = d_min + step * decimal.Decimal(bi)
                            if step >= 1:
                                val = val.to_integral_value()
                            sv = str(val)
                            if sv not in seen_b and d_min < val < d_max:
                                seen_b.add(sv)
                                boundaries.append(val)
                except Exception:
                    boundaries = []
        else:
            # 文本/日期主键：拉取最多 2000 个去重样本取分位边界
            samp_sql = f"SELECT DISTINCT {q_k0_src} FROM {src_tbl_ref}"
            samp_where = _combine_where(src_where, f"{q_k0_src} IS NOT NULL")
            samp_sql += f" WHERE {samp_where}"
            _, s_rows = self.ctx.query_engine.execute_readonly_aggregate(
                src_prof.connection_id, samp_sql, timeout_sec=timeout_sec, max_rows=2000, cancel_event=cancel_ev
            )
            vals = sorted({str(r[0]) for r in s_rows if r and r[0] is not None})
            if len(vals) >= 4:
                n_b = min(bucket_count, len(vals) // 2)
                for bi in range(1, n_b):
                    idx_q = int(len(vals) * bi / n_b)
                    b_val = vals[idx_q]
                    if not boundaries or boundaries[-1] != b_val:
                        boundaries.append(b_val)

        if not boundaries:
            # 无法有效分桶（如主键全同值），自动回退流式精确比对
            return self._run_streaming_indexed_diff(
                src_prof=src_prof,
                tgt_prof=tgt_prof,
                src_tbl_ref=src_tbl_ref,
                tgt_tbl_ref=tgt_tbl_ref,
                active_pairs=active_pairs,
                key_pair_indices=key_pair_indices,
                src_where=src_where,
                tgt_where=tgt_where,
                wl_cfg=wl_cfg,
                col_stats=col_stats,
                row_count_source=1,
                row_count_target=1,
                sample_limit=sample_limit,
                timeout_sec=timeout_sec,
                cancel_ev=cancel_ev,
                on_sub_progress=on_sub_progress,
                sql_evidence=sql_evidence,
                engine_label_override="streaming_indexed_fallback",
            )

        # 构建互斥完备的跨方言区间桶谓词列表
        buckets: List[Dict[str, str]] = [
            {
                "bucket_id": "B0_NULL",
                "label": f"{k0_src} IS NULL",
                "src_pred": f"{q_k0_src} IS NULL",
                "tgt_pred": f"{q_k0_tgt} IS NULL",
            }
        ]
        prev_b = None
        for bi, b_val in enumerate(boundaries, start=1):
            s_lit = _sql_literal(b_val, src_prof.db_type, is_numeric=k0_is_num)
            t_lit = _sql_literal(b_val, tgt_prof.db_type, is_numeric=k0_is_num)
            if prev_b is None:
                buckets.append(
                    {
                        "bucket_id": f"B{bi}",
                        "label": f"< {b_val}",
                        "src_pred": f"{q_k0_src} < {s_lit}",
                        "tgt_pred": f"{q_k0_tgt} < {t_lit}",
                    }
                )
            else:
                s_prev = _sql_literal(prev_b, src_prof.db_type, is_numeric=k0_is_num)
                t_prev = _sql_literal(prev_b, tgt_prof.db_type, is_numeric=k0_is_num)
                buckets.append(
                    {
                        "bucket_id": f"B{bi}",
                        "label": f"[{prev_b}, {b_val})",
                        "src_pred": f"{q_k0_src} >= {s_prev} AND {q_k0_src} < {s_lit}",
                        "tgt_pred": f"{q_k0_tgt} >= {t_prev} AND {q_k0_tgt} < {t_lit}",
                    }
                )
            prev_b = b_val
        s_last = _sql_literal(prev_b, src_prof.db_type, is_numeric=k0_is_num)
        t_last = _sql_literal(prev_b, tgt_prof.db_type, is_numeric=k0_is_num)
        buckets.append(
            {
                "bucket_id": f"B{len(boundaries) + 1}",
                "label": f">= {prev_b}",
                "src_pred": f"{q_k0_src} >= {s_last}",
                "tgt_pred": f"{q_k0_tgt} >= {t_last}",
            }
        )

        # 选取前 6 个数值列作为每桶校验和指纹
        num_pairs = [p for p in active_pairs if p.get("is_numeric")][:6]
        matched_rows_total = 0
        only_src_total = 0
        only_tgt_total = 0
        val_diff_total = 0
        dup_src_total = 0
        dup_tgt_total = 0
        exempt_total = 0
        exempt_rules_total: Dict[str, int] = {}
        samples_total: List[Dict[str, Any]] = []
        dirty_buckets: List[Dict[str, Any]] = []
        matched_buckets = 0

        for bi, bk in enumerate(buckets):
            if cancel_ev.is_set():
                return {"cancelled": True}
            on_sub_progress(
                0.28 + 0.36 * (bi / max(1, len(buckets))),
                "分桶聚合定位",
                f"正在比对分桶 {bi + 1}/{len(buckets)} ({bk['label']})",
            )
            s_exprs = ["COUNT(*)"] + [
                f"SUM({quote_dialect_ident(p['src_col'], src_prof.db_type)})" for p in num_pairs
            ]
            t_exprs = ["COUNT(*)"] + [
                f"SUM({quote_dialect_ident(p['tgt_col'], tgt_prof.db_type)})" for p in num_pairs
            ]
            sw = _combine_where(src_where, bk["src_pred"])
            tw = _combine_where(tgt_where, bk["tgt_pred"])
            s_sql = f"SELECT {', '.join(s_exprs)} FROM {src_tbl_ref} WHERE {sw}"
            t_sql = f"SELECT {', '.join(t_exprs)} FROM {tgt_tbl_ref} WHERE {tw}"

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                fs = pool.submit(
                    self.ctx.query_engine.execute_readonly_aggregate,
                    src_prof.connection_id, s_sql, timeout_sec=timeout_sec, max_rows=2, cancel_event=cancel_ev,
                )
                ft = pool.submit(
                    self.ctx.query_engine.execute_readonly_aggregate,
                    tgt_prof.connection_id, t_sql, timeout_sec=timeout_sec, max_rows=2, cancel_event=cancel_ev,
                )
                _, sr = fs.result()
                _, tr = ft.result()

            sv = sr[0] if sr else [0]
            tv = tr[0] if tr else [0]
            cnt_a = int(sv[0] or 0)
            cnt_b = int(tv[0] or 0)
            sums_ok = cnt_a == cnt_b
            if sums_ok:
                for ni, npair in enumerate(num_pairs, start=1):
                    eq, _ = values_equal(
                        sv[ni] if ni < len(sv) else None,
                        tv[ni] if ni < len(tv) else None,
                        col_name=npair["src_col"],
                        config=wl_cfg,
                        col_override=npair["col_override"],
                    )
                    if not eq:
                        sums_ok = False
                        break
            if sums_ok:
                matched_buckets += 1
                matched_rows_total += cnt_a
            else:
                dirty_buckets.append({**bk, "cnt_a": cnt_a, "cnt_b": cnt_b, "sw": sw, "tw": tw})

        # 仅对差异桶下钻执行零错位流式精确比对
        for di, dbk in enumerate(dirty_buckets):
            if cancel_ev.is_set():
                return {"cancelled": True}
            on_sub_progress(
                0.66 + 0.30 * (di / max(1, len(dirty_buckets))),
                "差异桶精准下钻",
                f"正在下钻差异桶 {di + 1}/{len(dirty_buckets)} ({dbk['label']} · A:{dbk['cnt_a']:,} vs B:{dbk['cnt_b']:,})",
            )
            sub_res = self._run_streaming_indexed_diff(
                src_prof=src_prof,
                tgt_prof=tgt_prof,
                src_tbl_ref=src_tbl_ref,
                tgt_tbl_ref=tgt_tbl_ref,
                active_pairs=active_pairs,
                key_pair_indices=key_pair_indices,
                src_where=dbk["sw"],
                tgt_where=dbk["tw"],
                wl_cfg=wl_cfg,
                col_stats=col_stats,
                row_count_source=max(1, dbk["cnt_a"]),
                row_count_target=max(1, dbk["cnt_b"]),
                sample_limit=max(0, sample_limit - len(samples_total)),
                timeout_sec=timeout_sec,
                cancel_ev=cancel_ev,
                on_sub_progress=lambda *_a: None,
                sql_evidence=sql_evidence,
            )
            if sub_res.get("cancelled"):
                return {"cancelled": True}
            matched_rows_total += int(sub_res.get("matched_rows") or 0)
            only_src_total += int(sub_res.get("only_in_source_count") or 0)
            only_tgt_total += int(sub_res.get("only_in_target_count") or 0)
            val_diff_total += int(sub_res.get("value_diff_rows") or 0)
            dup_src_total += int(sub_res.get("dup_key_source") or 0)
            dup_tgt_total += int(sub_res.get("dup_key_target") or 0)
            exempt_total += int(sub_res.get("exempt_cell_count") or 0)
            for rk, rv in (sub_res.get("exempt_by_rule") or {}).items():
                exempt_rules_total[rk] = exempt_rules_total.get(rk, 0) + int(rv or 0)
            if len(samples_total) < sample_limit:
                samples_total.extend((sub_res.get("diff_samples") or [])[: sample_limit - len(samples_total)])

        return {
            "engine_used": "bucketed_range_drilldown",
            "matched_rows": matched_rows_total,
            "only_in_source_count": only_src_total,
            "only_in_target_count": only_tgt_total,
            "value_diff_rows": val_diff_total,
            "dup_key_source": dup_src_total,
            "dup_key_target": dup_tgt_total,
            "exempt_cell_count": exempt_total,
            "exempt_by_rule": exempt_rules_total,
            "diff_samples": samples_total,
            "bucket_summary": {
                "total_buckets": len(buckets),
                "matched_buckets": matched_buckets,
                "dirty_buckets": len(dirty_buckets),
                "dirty_labels": [b["label"] for b in dirty_buckets[:20]],
            },
        }
