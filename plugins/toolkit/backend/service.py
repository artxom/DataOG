"""便利工具箱核心业务编排服务 (service.py)."""

from __future__ import annotations

import inspect
import re
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.platform.context import PlatformContext

from .ai_assistant import ToolkitAIAssistant
from .audit import AUDIT_ITEMS_TABLE, AUDIT_RUNS_TABLE, AuditService
from .db_session import TABLE_LOCK_REGISTRY, TableLockConflictError
from .ddl_snapshots import DDL_SNAPSHOTS_TABLE, DdlSnapshotService, parse_imported_bundle
from .dialects import describe_connection_dialect
from .dialects.base import clean_column_name_input, extract_string_type_length
from .dialects.inceptor import parse_inceptor_create_table_ddl
from .presets import PRESETS_TABLE, PresetService
from .run_lifecycle import (
    ACTIVE_RUN_REGISTRY,
    reconcile_stale_running_runs,
    terminate_or_reclaim_run,
)
from .tools import get_tool_registry
from .tools.copy_date import LIVE_PROGRESS_STORE
from .tools.ddl_sync import DDL_SYNC_PROGRESS_STORE
from .tools.kill_lock import KILL_LOCK_PROGRESS_STORE

META_KEY_LAST_TOOL = "toolkit_last_tool_id"
META_KEY_LAST_CONN = "toolkit_last_connection_id"
_ASYNC_BARRIER_TIMEOUT_SEC = 2.5
_ASYNC_BARRIER_POLL_SEC = 0.02


class _AsyncJobStore:
    """线程安全的有界 TTL 后台异步执行任务注册表（用于 HTTP 202 异步提交与轮询收口）."""

    def __init__(self, *, max_entries: int = 128, ttl_sec: float = 3600.0) -> None:
        self._lock = threading.RLock()
        self._max_entries = max(8, int(max_entries))
        self._ttl_sec = max(60.0, float(ttl_sec))
        self._jobs: Dict[str, Dict[str, Any]] = {}

    def _evict_locked(self, now_mono: float) -> None:
        expired = [
            k
            for k, v in self._jobs.items()
            if v.get("done") and (now_mono - float(v.get("_mono_ts", now_mono))) >= self._ttl_sec
        ]
        for k in expired:
            self._jobs.pop(k, None)
        if len(self._jobs) >= self._max_entries:
            removable = sorted(
                ((k, v) for k, v in self._jobs.items() if v.get("done")),
                key=lambda kv: float(kv[1].get("_mono_ts", 0.0)),
            )
            if not removable:
                removable = sorted(self._jobs.items(), key=lambda kv: float(kv[1].get("_mono_ts", 0.0)))
            over = len(self._jobs) - self._max_entries + 1
            for k, _ in removable[: max(1, over)]:
                self._jobs.pop(k, None)

    def create(self, task_id: str, tool: str) -> None:
        tid = str(task_id or "").strip()
        if not tid:
            return
        now_mono = time.monotonic()
        with self._lock:
            self._evict_locked(now_mono)
            self._jobs[tid] = {
                "_mono_ts": now_mono,
                "task_id": tid,
                "tool": str(tool or ""),
                "status": "RUNNING",
                "done": False,
                "run_id": "",
                "result": None,
                "error": None,
                "created_at": time.time(),
                "finished_at": None,
            }

    def set_run_id(self, task_id: str, run_id: str) -> None:
        tid = str(task_id or "").strip()
        rid = str(run_id or "").strip()
        if not tid or not rid:
            return
        with self._lock:
            rec = self._jobs.get(tid)
            if rec is not None:
                rec["run_id"] = rid
                rec["_mono_ts"] = time.monotonic()

    def finish(self, task_id: str, result: Dict[str, Any]) -> None:
        tid = str(task_id or "").strip()
        if not tid:
            return
        now_mono = time.monotonic()
        with self._lock:
            rec = self._jobs.get(tid)
            if rec is None:
                return
            rec["_mono_ts"] = now_mono
            rec["done"] = True
            rec["result"] = result
            rec["error"] = None
            if isinstance(result, dict):
                if result.get("run_id"):
                    rec["run_id"] = str(result["run_id"])
                rec["status"] = str(result.get("status") or "SUCCESS")
            else:
                rec["status"] = "SUCCESS"
            rec["finished_at"] = time.time()

    def fail(self, task_id: str, error: str, *, status: str = "FAILED") -> None:
        tid = str(task_id or "").strip()
        if not tid:
            return
        now_mono = time.monotonic()
        with self._lock:
            rec = self._jobs.get(tid)
            if rec is None:
                return
            rec["_mono_ts"] = now_mono
            rec["done"] = True
            rec["result"] = None
            rec["error"] = str(error or "后台执行异常")
            rec["status"] = str(status or "FAILED")
            rec["finished_at"] = time.time()

    def remove(self, task_id: str) -> None:
        tid = str(task_id or "").strip()
        if not tid:
            return
        with self._lock:
            self._jobs.pop(tid, None)

    def get(self, task_id: str) -> Optional[Dict[str, Any]]:
        tid = str(task_id or "").strip()
        if not tid:
            return None
        now_mono = time.monotonic()
        with self._lock:
            rec = self._jobs.get(tid)
            if rec is None:
                return None
            if rec.get("done") and (now_mono - float(rec.get("_mono_ts", now_mono))) >= self._ttl_sec:
                self._jobs.pop(tid, None)
                return None
            return {k: v for k, v in rec.items() if not k.startswith("_")}

    def clear(self) -> None:
        with self._lock:
            self._jobs.clear()


_ASYNC_JOBS = _AsyncJobStore(max_entries=128, ttl_sec=3600.0)


def _start_platform_task_progress(
    task_progress: Any,
    task_id: str,
    title: str,
    detail: str,
) -> None:
    """兼容真实 Data.O.G ImportProgressHub（保持 ActivityHub L3 活跃）与离线 SDK _DevProgressHub."""
    if task_progress is None or not task_id:
        return
    start_fn = getattr(task_progress, "start", None)
    if not callable(start_fn):
        return
    kw: Dict[str, Any] = {"detail": detail}
    try:
        sig_params = inspect.signature(start_fn).parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values())
        if has_var_kw or "source" in sig_params:
            kw["source"] = "plugin:toolkit"
        if has_var_kw or "metadata" in sig_params:
            kw["metadata"] = {"async_mode": True, "plugin_id": "toolkit"}
    except Exception:
        pass
    try:
        start_fn(task_id, title, **kw)
    except Exception:
        pass


def _finish_platform_task_progress(
    task_progress: Any,
    task_id: str,
    *,
    stage: str,
    detail: str,
    warning: str = "",
    processed: int = 0,
    total: int = 0,
) -> None:
    if task_progress is None or not task_id:
        return
    try:
        if callable(getattr(task_progress, "is_cancelled", None)) and task_progress.is_cancelled(task_id):
            return
        finish_fn = getattr(task_progress, "finish", None)
        if callable(finish_fn):
            finish_fn(
                task_id,
                stage=stage,
                detail=detail,
                warning=warning,
                processed=processed,
                total=total,
            )
    except Exception:
        pass


def _fail_platform_task_progress(task_progress: Any, task_id: str, error: str) -> None:
    if task_progress is None or not task_id:
        return
    try:
        if callable(getattr(task_progress, "is_cancelled", None)) and task_progress.is_cancelled(task_id):
            return
        fail_fn = getattr(task_progress, "fail", None)
        if callable(fail_fn):
            fail_fn(task_id, str(error or "执行失败"))
    except Exception:
        pass

_DATE_COL_NAME_HINT_RE = re.compile(
    r"(?:^|_)(?:dt|date|day|ymd|rq|pt|p_dt|pt_dt|part_dt|partdate|biz_dt|bizdate|etl_dt|etldate|"
    r"stat_dt|statdate|data_dt|datadate|tx_dt|txdate|tx_time|tr_dt|trdate|trade_dt|settle_dt|"
    r"load_dt|loaddate|batch_dt|work_dt|proc_dt|rpt_dt|snap_dt|snsh_dt|dw_snsh_dt|asof_dt|"
    r"open_date|create_time|create_dt|update_time|update_dt|modify_dt|busi_date|busidate|"
    r"acct_date|acctdate|ods_date|odsdate|occur_dt|post_dt|trans_dt|eff_dt|exp_dt|"
    r"sjrq|jyrq|tjrq|cjrq|khrq|ywrq|qsrq|gzrq|jzrq)(?:$|_)",
    re.IGNORECASE,
)


class ToolkitService:
    """统一编排工具注册表、方言能力展示、不可变审计账本、工作区模板与轻量 AI 辅助."""

    def __init__(self, ctx: PlatformContext) -> None:
        self.ctx = ctx
        self.audit = AuditService(ctx.store)
        self.presets = PresetService(ctx.store)
        self.ddl_snapshots = DdlSnapshotService(ctx.store)
        self.ai = ToolkitAIAssistant(ctx)
        self.registry = get_tool_registry()

    @staticmethod
    def ensure_schema(store: Any) -> None:
        AuditService.ensure_schema(store)
        PresetService.ensure_schema(store)
        DdlSnapshotService.ensure_schema(store)

    @staticmethod
    def on_startup(ctx: Any) -> None:
        ToolkitService.ensure_schema(ctx.store)
        reconcile_stale_running_runs(ctx.store, task_progress=getattr(ctx, "task_progress", None))

    def get_overview(self) -> Dict[str, Any]:
        task_progress = getattr(self.ctx, "task_progress", None)
        reconcile_stale_running_runs(self.ctx.store, task_progress=task_progress)

        conns_raw = self.ctx.connection_hub.list_profiles() or []
        enriched_conns: List[Dict[str, Any]] = []
        for c in conns_raw:
            item = dict(c)
            item["dialect"] = describe_connection_dialect(item)
            enriched_conns.append(item)

        recent_runs = self.audit.list_runs(page=1, page_size=12)
        for item in recent_runs.get("items") or []:
            item["is_live"] = ACTIVE_RUN_REGISTRY.is_run_alive(
                str(item.get("run_id") or ""), task_progress=task_progress
            )
        presets = self.presets.list_presets()
        ddl_snapshots = self.ddl_snapshots.list_snapshots(limit=50)
        llm_models = []
        try:
            llm_models = self.ctx.llm_hub.list_available_models() or []
        except Exception:
            llm_models = []

        return {
            "ok": True,
            "plugin_id": "toolkit",
            "tables": {
                "workspace": [PRESETS_TABLE, DDL_SNAPSHOTS_TABLE],
                "private": [AUDIT_RUNS_TABLE, AUDIT_ITEMS_TABLE],
            },
            "last_tool_id": self.ctx.store.get_meta(META_KEY_LAST_TOOL, "copy_date") or "copy_date",
            "last_connection_id": self.ctx.store.get_meta(META_KEY_LAST_CONN, "") or "",
            "tools": self.registry.list_descriptors(include_planned=True),
            "connections": enriched_conns,
            "recent_runs": recent_runs["items"],
            "total_runs": recent_runs["total"],
            "presets": presets,
            "ddl_snapshots": ddl_snapshots,
            "active_locks": TABLE_LOCK_REGISTRY.snapshot(),
            "active_runs": ACTIVE_RUN_REGISTRY.snapshot(task_progress=task_progress),
            "ai_ready": len(llm_models) > 0,
            "ai_models": llm_models[:8],
        }

    def list_tools(self) -> List[Dict[str, Any]]:
        return self.registry.list_descriptors(include_planned=True)

    def suggest_date_columns(self, connection_id: str, tables: List[str]) -> Dict[str, Any]:
        """根据已勾选表的元数据自动联想候选日期列（优先识别分区键及 DATE/VARCHAR/INT 日期列，按命中表数和置信度排序）."""
        scored: Dict[str, Dict[str, Any]] = {}
        prof = self.ctx.connection_hub.require_profile(connection_id)
        def_schema = str(getattr(prof, "default_schema", "") or "")

        for raw_fq in (tables or [])[:15]:
            fq = str(raw_fq or "").strip()
            if not fq:
                continue
            if "." in fq:
                sch, tbl = fq.split(".", 1)
            else:
                sch, tbl = def_schema, fq
            try:
                tmeta = self.ctx.metadata_hub.get_table_metadata(connection_id, sch, tbl)
            except Exception:
                continue
            if not tmeta:
                continue

            cols = tmeta.get("columns", []) if isinstance(tmeta, dict) else (getattr(tmeta, "columns", None) or [])
            raw_pkeys = (
                tmeta.get("partition_keys", [])
                if isinstance(tmeta, dict)
                else (getattr(tmeta, "partition_keys", None) or [])
            )
            raw_ddl = str(
                (tmeta.get("raw_ddl") if isinstance(tmeta, dict) else getattr(tmeta, "raw_ddl", "")) or ""
            ).strip()

            part_key_set: set[str] = set()
            part_key_names: List[str] = []
            part_type_hints: Dict[str, str] = {}
            for pk in raw_pkeys or ():
                pkn = clean_column_name_input(pk)
                if pkn and pkn.lower() not in part_key_set:
                    part_key_set.add(pkn.lower())
                    part_key_names.append(pkn)

            if raw_ddl:
                ddl_parsed = parse_inceptor_create_table_ddl(raw_ddl)
                for pm in ddl_parsed.get("partition_cols") or ():
                    pkn = clean_column_name_input(pm.name)
                    if not pkn:
                        continue
                    if pkn.lower() not in part_key_set:
                        part_key_set.add(pkn.lower())
                        part_key_names.append(pkn)
                    if pm.raw_type:
                        part_type_hints.setdefault(pkn.lower(), pm.raw_type)

            # 合并普通列与分区键（兼容 metadata_hub 仅缓存普通列而分区键挂在 partition_keys/raw_ddl 的场景）
            cand_cols: Dict[str, Tuple[str, str, bool]] = {}
            for c in cols:
                cname = clean_column_name_input(
                    c.get("column_name") if isinstance(c, dict) else getattr(c, "column_name", "") or ""
                )
                ctype = str(c.get("data_type") if isinstance(c, dict) else getattr(c, "data_type", "") or "").strip()
                if not cname:
                    continue
                kl = cname.lower()
                is_pk = kl in part_key_set or bool(
                    c.get("is_partition_key") if isinstance(c, dict) else getattr(c, "is_partition_key", False)
                )
                if is_pk:
                    part_key_set.add(kl)
                cand_cols[kl] = (cname, ctype or part_type_hints.get(kl, ""), is_pk)

            for pkn in part_key_names:
                kl = pkn.lower()
                if kl not in cand_cols:
                    cand_cols[kl] = (pkn, part_type_hints.get(kl, ""), True)

            for kl, (cname, ctype, is_pk) in cand_cols.items():
                low_t = ctype.lower()
                score = 0
                if is_pk:
                    score += 6
                if "date" in low_t or "time" in low_t:
                    score += 4
                if _DATE_COL_NAME_HINT_RE.search(cname):
                    score += 5
                str_len = extract_string_type_length(ctype)
                if str_len in (8, 10):
                    score += 2
                if is_pk and (
                    not low_t
                    or any(tok in low_t for tok in ("varchar", "char", "string", "int", "date", "time"))
                ):
                    score += 2
                if score <= 0:
                    continue
                cur = scored.get(kl) or {
                    "column_name": cname,
                    "data_type": ctype,
                    "table_hits": 0,
                    "score": 0,
                    "is_partition_key": False,
                }
                cur["table_hits"] += 1
                cur["score"] += score
                if is_pk:
                    cur["is_partition_key"] = True
                if not cur["data_type"] and ctype:
                    cur["data_type"] = ctype
                scored[kl] = cur

        ranked = sorted(scored.values(), key=lambda x: (-x["table_hits"], -x["score"], x["column_name"].lower()))
        return {"ok": True, "suggestions": ranked[:12]}

    def plan_copy_date(
        self,
        params: Dict[str, Any],
        *,
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        conn_id = str(params.get("connection_id") or "").strip()
        if conn_id:
            try:
                self.ctx.store.save_meta(META_KEY_LAST_CONN, conn_id)
                self.ctx.store.save_meta(META_KEY_LAST_TOOL, "copy_date")
            except Exception:
                pass
        tool = self.registry.get("copy_date")
        return tool.plan(self.ctx, params, progress_cb=progress_cb, cancel_check=cancel_check)

    def execute_copy_date(
        self,
        params: Dict[str, Any],
        *,
        task_id: str = "",
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        conn_id = str(params.get("connection_id") or "").strip()
        if conn_id:
            try:
                self.ctx.store.save_meta(META_KEY_LAST_CONN, conn_id)
                self.ctx.store.save_meta(META_KEY_LAST_TOOL, "copy_date")
            except Exception:
                pass
        tool = self.registry.get("copy_date")
        return tool.execute(
            self.ctx, params, task_id=task_id, progress_cb=progress_cb, cancel_check=cancel_check
        )

    def _reconstruct_result_from_audit(self, run_row: Dict[str, Any], tool_kind: str) -> Dict[str, Any]:
        """当内存 _ASYNC_JOBS 条目已过期或跨会话重连时，基于不可变审计账本重建最小终态回执."""
        rid = str(run_row.get("run_id") or "")
        items: List[Dict[str, Any]] = []
        digest_valid = True
        try:
            detail = self.audit.get_run_detail(rid, include_items=True)
            run_row = detail.get("run") or run_row
            items = list(detail.get("items") or [])
            digest_valid = bool(detail.get("digest_valid", True))
        except Exception:
            pass

        snap = run_row.get("plan_snapshot") if isinstance(run_row.get("plan_snapshot"), dict) else {}
        params = run_row.get("params") if isinstance(run_row.get("params"), dict) else {}
        status = str(run_row.get("status") or "UNKNOWN")
        err_msg = str(run_row.get("error_message") or "")
        tables: List[Dict[str, Any]] = []
        failed_tables: List[str] = []
        for it in items:
            if str(it.get("phase") or "") != "TABLE_SUMMARY":
                continue
            sch = str(it.get("schema_name") or "")
            tbl = str(it.get("table_name") or "")
            fq = f"{sch}.{tbl}" if sch and tbl else (tbl or sch)
            st_it = str(it.get("status") or "")
            if st_it == "FAILED" and fq:
                failed_tables.append(fq)
            aff_rows = int(it.get("affected_rows") or 0)
            tables.append(
                {
                    "fq_name": fq,
                    "schema_name": sch,
                    "table_name": tbl,
                    "status": st_it,
                    "duration_ms": int(it.get("duration_ms") or 0),
                    "message": str(it.get("error_message") or ""),
                    "inserted_rows": aff_rows,
                    "restored_rows": aff_rows,
                }
            )

        summary: Dict[str, Any] = {
            "matched_tables": int(run_row.get("matched_tables") or 0),
            "succeeded_tables": int(run_row.get("succeeded_tables") or 0),
            "failed_tables": int(run_row.get("failed_tables") or 0),
            "skipped_tables": int(run_row.get("skipped_tables") or 0),
            "total_deleted_rows": int(run_row.get("total_deleted_rows") or 0),
            "total_inserted_rows": int(run_row.get("total_inserted_rows") or 0),
            "total_truncated_partitions": int(run_row.get("total_truncated_partitions") or 0),
            "total_added_partitions": int(run_row.get("total_added_partitions") or 0),
            "total_split_partitions": int(run_row.get("total_split_partitions") or 0),
            "duration_ms": int(run_row.get("duration_ms") or 0),
        }
        for extra_k in (
            "created_count",
            "rebuilt_count",
            "backed_up_count",
            "restored_tables_count",
            "fk_total",
            "fk_succeeded",
            "fk_failed",
            "requested_concurrency",
            "effective_concurrency",
            "concurrency_note",
            "sampling",
        ):
            if extra_k in snap:
                summary[extra_k] = snap[extra_k]

        res: Dict[str, Any] = {
            "ok": status != "FAILED",
            "tool_id": str(run_row.get("tool_id") or ("copy_date" if tool_kind == "copy_date" else "ddl_extract_restore")),
            "run_id": rid,
            "status": status,
            "connection_name": str(run_row.get("connection_name") or ""),
            "target_connection_id": str(run_row.get("target_connection_id") or ""),
            "target_connection_name": str(run_row.get("target_connection_name") or ""),
            "audit_digest": str(run_row.get("audit_digest") or ""),
            "digest_valid": digest_valid,
            "report_text": str(run_row.get("report_text") or ""),
            "error": err_msg,
            "message": err_msg or f"执行结束 ({status})",
            "options": run_row.get("options") if isinstance(run_row.get("options"), dict) else {},
            "summary": summary,
            "tables": tables,
            "failed_tables": failed_tables,
            "reconstructed_from_audit": True,
        }
        if tool_kind == "ddl_sync":
            res["mode"] = str(params.get("mode") or snap.get("mode") or "direct_sync")
            res["dialect_direction"] = str(snap.get("dialect_direction") or "")
            res["snapshot_id"] = str(snap.get("snapshot_id") or "")
            res["snapshot_name"] = str(snap.get("snapshot_name") or "")
            res["backup_tables"] = list(snap.get("backup_tables") or [])
        return res

    def _submit_background_tool(
        self,
        *,
        tool_kind: str,
        task_id: str,
        title: str,
        start_detail: str,
        progress_store: Any,
        runner_fn: Callable[[str, Optional[Callable[..., None]], Optional[Callable[[], bool]]], Dict[str, Any]],
        count_fn: Callable[[Dict[str, Any]], Tuple[int, int]],
        barrier_timeout_sec: float = _ASYNC_BARRIER_TIMEOUT_SEC,
    ) -> Dict[str, Any]:
        """通用异步任务提交流程：后台守护线程 + ActivityHub L3 联动 + 短屏障透传 400/409 即时冲突."""
        tid = str(task_id or "").strip() or f"toolkit_{tool_kind}_{uuid.uuid4().hex[:12]}"
        task_progress = getattr(self.ctx, "task_progress", None)
        _ASYNC_JOBS.create(tid, tool_kind)
        _start_platform_task_progress(task_progress, tid, title, start_detail)

        reporter = (
            task_progress.make_reporter(tid)
            if (task_progress is not None and callable(getattr(task_progress, "make_reporter", None)))
            else None
        )
        cancel_check = (
            (lambda: bool(task_progress.is_cancelled(tid)))
            if (task_progress is not None and callable(getattr(task_progress, "is_cancelled", None)))
            else None
        )

        barrier_lock = threading.Lock()
        barrier_released = False
        early_exc_box: List[Optional[BaseException]] = [None]
        early_signal = threading.Event()
        job_done_event = threading.Event()

        def _bg_worker() -> None:
            nonlocal barrier_released
            try:
                res = runner_fn(tid, reporter, cancel_check)
                _ASYNC_JOBS.finish(tid, res)
                processed, total = count_fn(res) if isinstance(res, dict) else (0, 0)
                detail = str(res.get("message") or res.get("error") or "执行完成") if isinstance(res, dict) else "执行完成"
                warning = str(res.get("warning") or "") if isinstance(res, dict) else ""
                _finish_platform_task_progress(
                    task_progress,
                    tid,
                    stage="处理完成",
                    detail=detail,
                    warning=warning,
                    processed=processed,
                    total=total,
                )
            except BaseException as exc:
                handoff_sync = False
                with barrier_lock:
                    if not barrier_released:
                        early_exc_box[0] = exc
                        handoff_sync = True
                if handoff_sync:
                    early_signal.set()
                    return
                err_text = str(exc) or type(exc).__name__
                is_cancelled_tp = bool(cancel_check and cancel_check())
                term_st = "CANCELLED" if is_cancelled_tp else "FAILED"
                _ASYNC_JOBS.fail(tid, err_text, status=term_st)
                _fail_platform_task_progress(task_progress, tid, err_text)
                try:
                    progress_store.mark_terminal(tid, term_st, err_text)
                except Exception:
                    pass
            finally:
                job_done_event.set()
                early_signal.set()

        t = threading.Thread(target=_bg_worker, name=f"toolkit-async-{tool_kind}-{tid[:8]}", daemon=True)
        t.start()

        # 短预启动屏障：即时校验异常 / 409 TABLE_LOCK_CONFLICT 仍同步抛出；一旦拿到 run_id 或任务就绪即刻返回 202
        deadline = time.monotonic() + max(0.05, float(barrier_timeout_sec))
        detected_run_id = ""
        while time.monotonic() < deadline:
            with barrier_lock:
                if early_exc_box[0] is not None:
                    barrier_released = True
                    exc_to_raise = early_exc_box[0]
                    _ASYNC_JOBS.remove(tid)
                    _fail_platform_task_progress(task_progress, tid, str(exc_to_raise))
                    raise exc_to_raise

            snap = progress_store.get(tid)
            if isinstance(snap, dict) and snap.get("run_id"):
                detected_run_id = str(snap["run_id"])
                _ASYNC_JOBS.set_run_id(tid, detected_run_id)
                break
            handle = ACTIVE_RUN_REGISTRY.resolve(tid)
            if handle is not None and getattr(handle, "run_id", ""):
                detected_run_id = str(handle.run_id)
                _ASYNC_JOBS.set_run_id(tid, detected_run_id)
                break
            if job_done_event.is_set():
                job_snap = _ASYNC_JOBS.get(tid) or {}
                detected_run_id = str(job_snap.get("run_id") or "")
                break
            early_signal.wait(timeout=_ASYNC_BARRIER_POLL_SEC)
            if early_signal.is_set() and not job_done_event.is_set():
                # 仅在 early_exc_box 触发时立刻重入顶部检查并抛出
                continue

        with barrier_lock:
            if early_exc_box[0] is not None:
                barrier_released = True
                exc_to_raise = early_exc_box[0]
                _ASYNC_JOBS.remove(tid)
                _fail_platform_task_progress(task_progress, tid, str(exc_to_raise))
                raise exc_to_raise
            barrier_released = True

        if not detected_run_id:
            snap = progress_store.get(tid)
            if isinstance(snap, dict) and snap.get("run_id"):
                detected_run_id = str(snap["run_id"])
                _ASYNC_JOBS.set_run_id(tid, detected_run_id)
            else:
                job_snap = _ASYNC_JOBS.get(tid) or {}
                detected_run_id = str(job_snap.get("run_id") or "")

        return {
            "ok": True,
            "accepted": True,
            "task_id": tid,
            "run_id": detected_run_id,
        }

    def _get_async_tool_progress(
        self,
        *,
        tool_kind: str,
        progress_store: Any,
        task_id: str,
        run_id: str = "",
    ) -> Dict[str, Any]:
        tid = str(task_id or "").strip()
        rid = str(run_id or "").strip()
        snap = progress_store.get(tid)
        if snap is None and rid:
            snap = progress_store.get(rid)
        job = _ASYNC_JOBS.get(tid)

        done = False
        result: Optional[Dict[str, Any]] = None
        error: Optional[str] = None
        if job is not None:
            done = bool(job.get("done"))
            result = job.get("result")
            error = job.get("error")
            if not rid and job.get("run_id"):
                rid = str(job["run_id"])
        if isinstance(snap, dict) and not rid and snap.get("run_id"):
            rid = str(snap["run_id"])

        # 仅当内存中无活跃 _ASYNC_JOBS 记录（如缓存已过期淘汰或跨重启重连）时才回查审计账本兜底，
        # 避免在 audit.finalize_run() 完成而 _ASYNC_JOBS.finish() 尚未落盘的竞态窗口提前返回精简回执
        if job is None and not done:
            lookup_key = rid or tid
            if lookup_key:
                try:
                    run_row = self.audit.find_run(lookup_key)
                except Exception:
                    run_row = None
                if run_row is not None:
                    st_up = str(run_row.get("status") or "").strip().upper()
                    if st_up and st_up != "RUNNING":
                        done = True
                        result = self._reconstruct_result_from_audit(run_row, tool_kind)
                        if st_up == "FAILED" and run_row.get("error_message"):
                            error = str(run_row["error_message"])
                        if not rid:
                            rid = str(run_row.get("run_id") or "")

        found = (snap is not None) or (job is not None) or done
        eff_rid = rid or (str(result.get("run_id") or "") if isinstance(result, dict) else "")
        return {
            "ok": True,
            "found": found,
            "task_id": tid,
            "run_id": eff_rid,
            "progress": snap,
            "done": done,
            "result": result,
            "error": error,
        }

    def submit_copy_date_async(
        self,
        params: Dict[str, Any],
        task_id: str = "",
    ) -> Dict[str, Any]:
        """异步提交批量日期复制任务（即时同步校验入参、连接与表锁冲突，就绪后立即返回 202 任务句柄）."""
        tool = self.registry.get("copy_date")
        if hasattr(tool, "_validate_and_parse_inputs"):
            conn_id = tool._validate_and_parse_inputs(params)[0]
        else:
            conn_id = str(params.get("connection_id") or "").strip()
            if not conn_id:
                raise ValueError("请先选择目标数据源连接")
        self.ctx.connection_hub.require_profile(conn_id)
        return self._submit_background_tool(
            tool_kind="copy_date",
            task_id=task_id,
            title="批量日期复制 · 执行引擎",
            start_detail="正在加锁初始化并创建不可变审计批次...",
            progress_store=LIVE_PROGRESS_STORE,
            runner_fn=lambda tid, cb, cc: self.execute_copy_date(
                params, task_id=tid, progress_cb=cb, cancel_check=cc
            ),
            count_fn=lambda r: (
                int((r.get("summary") or {}).get("succeeded_tables") or 0),
                int((r.get("summary") or {}).get("matched_tables") or 0),
            ),
        )

    def get_copy_date_progress(self, task_id: str, run_id: str = "") -> Dict[str, Any]:
        return self._get_async_tool_progress(
            tool_kind="copy_date",
            progress_store=LIVE_PROGRESS_STORE,
            task_id=task_id,
            run_id=run_id,
        )

    def scan_kill_lock(
        self,
        params: Dict[str, Any],
        *,
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        conn_id = str(params.get("connection_id") or "").strip()
        if conn_id:
            try:
                self.ctx.store.save_meta(META_KEY_LAST_CONN, conn_id)
                self.ctx.store.save_meta(META_KEY_LAST_TOOL, "dws_session_guard")
            except Exception:
                pass
        tool = self.registry.get("dws_session_guard")
        return tool.plan(self.ctx, params, progress_cb=progress_cb, cancel_check=cancel_check)

    def execute_kill_lock(
        self,
        params: Dict[str, Any],
        *,
        task_id: str = "",
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        conn_id = str(params.get("connection_id") or "").strip()
        if conn_id:
            try:
                self.ctx.store.save_meta(META_KEY_LAST_CONN, conn_id)
                self.ctx.store.save_meta(META_KEY_LAST_TOOL, "dws_session_guard")
            except Exception:
                pass
        tool = self.registry.get("dws_session_guard")
        return tool.execute(
            self.ctx, params, task_id=task_id, progress_cb=progress_cb, cancel_check=cancel_check
        )

    @staticmethod
    def get_kill_lock_progress(task_id: str) -> Dict[str, Any]:
        snap = KILL_LOCK_PROGRESS_STORE.get(str(task_id or "").strip())
        if not snap:
            return {"ok": True, "found": False, "progress": None}
        return {"ok": True, "found": True, "progress": snap}

    def plan_ddl_sync(
        self,
        params: Dict[str, Any],
        *,
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        conn_id = str(params.get("source_connection_id") or params.get("target_connection_id") or "").strip()
        if conn_id:
            try:
                self.ctx.store.save_meta(META_KEY_LAST_CONN, conn_id)
                self.ctx.store.save_meta(META_KEY_LAST_TOOL, "ddl_extract_restore")
            except Exception:
                pass
        tool = self.registry.get("ddl_extract_restore")
        return tool.plan(self.ctx, params, progress_cb=progress_cb, cancel_check=cancel_check)

    def execute_ddl_sync(
        self,
        params: Dict[str, Any],
        *,
        task_id: str = "",
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        conn_id = str(params.get("source_connection_id") or params.get("target_connection_id") or "").strip()
        if conn_id:
            try:
                self.ctx.store.save_meta(META_KEY_LAST_CONN, conn_id)
                self.ctx.store.save_meta(META_KEY_LAST_TOOL, "ddl_extract_restore")
            except Exception:
                pass
        tool = self.registry.get("ddl_extract_restore")
        return tool.execute(
            self.ctx, params, task_id=task_id, progress_cb=progress_cb, cancel_check=cancel_check
        )

    def submit_ddl_sync_async(
        self,
        params: Dict[str, Any],
        task_id: str = "",
    ) -> Dict[str, Any]:
        """异步提交表结构同步任务（即时同步校验入参、confirm_restore、连接与表锁冲突，就绪后立即返回 202 句柄）."""
        tool = self.registry.get("ddl_extract_restore")
        mode, src_conn_id, tgt_conn_id, _ = tool._validate_inputs(params)
        if mode != "extract_only" and not bool(params.get("confirm_restore", False)):
            raise ValueError("执行结构同步/还原前必须显式确认（confirm_restore=true），以防误重建目标库表")
        if src_conn_id:
            self.ctx.connection_hub.require_profile(src_conn_id)
        if tgt_conn_id:
            self.ctx.connection_hub.require_profile(tgt_conn_id)
        return self._submit_background_tool(
            tool_kind="ddl_sync",
            task_id=task_id,
            title="表结构同步 · 执行引擎",
            start_detail="正在初始化结构同步任务并创建不可变审计批次…",
            progress_store=DDL_SYNC_PROGRESS_STORE,
            runner_fn=lambda tid, cb, cc: self.execute_ddl_sync(
                params, task_id=tid, progress_cb=cb, cancel_check=cc
            ),
            count_fn=lambda r: (
                int((r.get("summary") or {}).get("succeeded_tables") or 0),
                max(1, int((r.get("summary") or {}).get("matched_tables") or 1)),
            ),
        )

    def get_ddl_sync_progress(self, task_id: str, run_id: str = "") -> Dict[str, Any]:
        return self._get_async_tool_progress(
            tool_kind="ddl_sync",
            progress_store=DDL_SYNC_PROGRESS_STORE,
            task_id=task_id,
            run_id=run_id,
        )

    def list_ddl_backups(
        self,
        *,
        connection_id: str = "",
        run_id: str = "",
        schema_filter: str = "",
    ) -> Dict[str, Any]:
        tool = self.registry.get("ddl_extract_restore")
        return tool.list_backups(
            self.ctx,
            connection_id=connection_id,
            run_id=run_id,
            schema_filter=schema_filter,
        )

    def cleanup_ddl_backups(
        self,
        params: Dict[str, Any],
        *,
        task_id: str = "",
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        tool = self.registry.get("ddl_extract_restore")
        return tool.cleanup_backups(
            self.ctx,
            params,
            task_id=task_id,
            progress_cb=progress_cb,
            cancel_check=cancel_check,
        )

    def list_ddl_snapshots(self, limit: int = 50) -> List[Dict[str, Any]]:
        return self.ddl_snapshots.list_snapshots(limit=limit)

    def get_ddl_snapshot(self, snapshot_id: str) -> Dict[str, Any]:
        return self.ddl_snapshots.get_snapshot(snapshot_id)

    def import_ddl_snapshot(
        self,
        *,
        content: str,
        filename: str = "",
        name: str = "",
        default_schema: str = "public",
        notes: str = "",
    ) -> Dict[str, Any]:
        parsed = parse_imported_bundle(content, filename=filename, default_schema=default_schema)
        snap_name = (
            str(name or "").strip()
            or parsed.get("name")
            or (re.sub(r"\.(?:json|csv|sql)$", "", str(filename or "").strip(), flags=re.IGNORECASE) if filename else "")
            or f"导入快照_{len(parsed['items'])}表"
        )
        saved = self.ddl_snapshots.save_snapshot(
            name=snap_name,
            items=parsed["items"],
            source_db_type=parsed.get("source_db_type") or "",
            source_env_label=parsed.get("source_env_label") or f"{parsed['format'].upper()} 导入",
            notes=notes or f"由 {filename or parsed['format']} 导入",
        )
        return {"ok": True, "format": parsed["format"], "snapshot": saved}

    def delete_ddl_snapshot(self, snapshot_id: str) -> bool:
        return self.ddl_snapshots.delete_snapshot(snapshot_id)

    def export_ddl_snapshot(self, snapshot_id: str, fmt: str = "sql") -> Tuple[bytes, str, str]:
        return self.ddl_snapshots.export_snapshot(snapshot_id, fmt=fmt)

    def list_audit_runs(
        self,
        *,
        tool_id: str = "",
        connection_id: str = "",
        status: str = "",
        keyword: str = "",
        page: int = 1,
        page_size: int = 30,
    ) -> Dict[str, Any]:
        task_progress = getattr(self.ctx, "task_progress", None)
        reconcile_stale_running_runs(self.ctx.store, task_progress=task_progress)
        res = self.audit.list_runs(
            tool_id=tool_id,
            connection_id=connection_id,
            status=status,
            keyword=keyword,
            page=page,
            page_size=page_size,
        )
        for item in res.get("items") or []:
            item["is_live"] = ACTIVE_RUN_REGISTRY.is_run_alive(
                str(item.get("run_id") or ""), task_progress=task_progress
            )
        return {"ok": True, **res}

    def get_audit_run(self, run_id: str) -> Dict[str, Any]:
        task_progress = getattr(self.ctx, "task_progress", None)
        reconcile_stale_running_runs(self.ctx.store, task_progress=task_progress)
        detail = self.audit.get_run_detail(run_id, include_items=True)
        run_obj = detail.get("run")
        if isinstance(run_obj, dict):
            run_obj["is_live"] = ACTIVE_RUN_REGISTRY.is_run_alive(
                str(run_obj.get("run_id") or run_id), task_progress=task_progress
            )
        return {"ok": True, **detail}

    def terminate_audit_run(self, run_id: str) -> Dict[str, Any]:
        clean_id = str(run_id or "").strip()
        if not clean_id:
            raise ValueError("缺少有效的审计批次号 run_id")
        return terminate_or_reclaim_run(
            self.ctx.store,
            clean_id,
            task_progress=getattr(self.ctx, "task_progress", None),
            reason="用户手动中止任务",
        )

    def abort_task(self, task_id: str) -> Dict[str, Any]:
        clean_id = str(task_id or "").strip()
        if not clean_id:
            raise ValueError("缺少有效的任务标识 task_id")
        task_progress = getattr(self.ctx, "task_progress", None)
        if task_progress is not None:
            try:
                task_progress.cancel(clean_id)
            except Exception:
                pass
        return terminate_or_reclaim_run(
            self.ctx.store,
            clean_id,
            task_progress=task_progress,
            reason="前端中止或页面退出触发任务终止",
        )

    def export_audit_run(self, run_id: str, fmt: str = "xlsx") -> Tuple[bytes, str, str]:
        return self.audit.export_run(run_id, fmt=fmt)

    def list_presets(self, tool_id: str = "") -> List[Dict[str, Any]]:
        return self.presets.list_presets(tool_id=tool_id)

    def save_preset(
        self,
        *,
        tool_id: str,
        name: str,
        config: Dict[str, Any],
        description: str = "",
        connection_id: str = "",
        preset_id: str = "",
    ) -> Dict[str, Any]:
        return self.presets.save_preset(
            tool_id=tool_id,
            name=name,
            config=config,
            description=description,
            connection_id=connection_id,
            preset_id=preset_id,
        )

    def delete_preset(self, preset_id: str) -> bool:
        return self.presets.delete_preset(preset_id)

    def ai_assist_params(self, instruction: str, connection_id: str = "") -> Dict[str, Any]:
        catalog_tables: List[str] = []
        if connection_id:
            try:
                tree = self.ctx.metadata_hub.get_catalog_tree(connection_id)
                for t in (tree.get("tables") or [])[:50]:
                    s = t.get("schema_name") or ""
                    n = t.get("table_name") or ""
                    if n:
                        catalog_tables.append(f"{s}.{n}" if s else n)
            except Exception:
                pass
        return self.ai.assist_copy_date_params(
            instruction=instruction,
            connection_id=connection_id,
            catalog_tables=catalog_tables,
        )

    def ai_analyze_plan(self, plan_result: Dict[str, Any]) -> Dict[str, Any]:
        return self.ai.analyze_plan(plan_result)

    def ai_diagnose_run(self, run_id: str) -> Dict[str, Any]:
        detail = self.audit.get_run_detail(run_id, include_items=True)
        return self.ai.diagnose_failed_run(detail)
