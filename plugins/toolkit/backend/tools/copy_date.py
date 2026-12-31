"""Tool #1: 批量日期数据复制引擎 (rdam.copy_date 系统化改造) (tools/copy_date.py)."""

from __future__ import annotations

import contextlib
import datetime
import inspect
import random
import re
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..audit import AuditService
from ..concurrency import (
    DEFAULT_CONCURRENCY,
    normalize_concurrency,
    resolve_effective_concurrency,
    run_parallel_with_sessions,
    should_stop,
)
from ..db_session import (
    ManagedDbSession,
    get_connection_profile_snapshot,
    is_transient_cluster_error,
    is_transport_broken_error,
    open_readonly_session,
    open_writable_session,
)
from ..run_lifecycle import (
    RunLifecycleGuard,
    acquire_table_locks_safely,
    register_progress_terminator,
)
from ..dialects import (
    DialectAdapter,
    ParsedTargetDates,
    TableInspectMeta,
    create_dialect_adapter,
    parse_single_date,
    parse_target_dates,
)
from ..dialects.base import (
    DayStepAction,
    build_sampling_summary,
    clean_column_name_input,
    compile_table_rule,
    estimate_sampled_rows,
    format_sample_percent,
    format_sampling_label,
    parse_sampling_options,
    pattern_matches,
)
from .base import BaseTool, ToolCategory, ToolDescriptor

_VALID_DATE_FORMATS = frozenset(
    {"auto", "YYYYMMDD", "YYYY-MM-DD", "YYYY/MM/DD", "INT_YYYYMMDD", "DATE", "TIMESTAMP_RANGE"}
)
_VALID_SPLIT_MODES = frozenset({"auto_maxvalue_and_gap", "maxvalue_only", "always_split", "disabled"})
_VALID_INCEPTOR_MODES = frozenset({"auto", "insert_overwrite", "acid_dml"})
_VALID_COMMIT_MODES = frozenset({"auto", "per_table", "per_day"})
_VALID_VERIFY_MODES = frozenset({"auto", "always", "never", "off"})

# 瞬态故障退避基线（秒）：第 1 次 2s + jitter，第 2 次 5s + jitter，后续温和递增
_RETRY_BASE_DELAYS: Tuple[float, ...] = (2.0, 5.0, 10.0, 15.0, 20.0)
_RETRY_JITTER_MAX: float = 0.5
_IDEMPOTENT_STEP_ACTIONS = frozenset(
    {
        "SET_SESSION",
        "TRUNCATE_PARTITION",
        "DROP_PARTITION",
        "DELETE",
        "INSERT_OVERWRITE",
    }
)
_CLEANUP_RETRY_ACTIONS = frozenset({"DELETE", "TRUNCATE_PARTITION", "DROP_PARTITION"})


def _is_step_idempotent_for_retry(step: DayStepAction, executed_sql: str) -> bool:
    """判定单步 SQL 在重试时是否严格幂等（严禁对裸 INSERT INTO 盲目重试导致重复写入）."""
    act = str(step.action_type or "").upper()
    if act in _IDEMPOTENT_STEP_ACTIONS:
        return True
    if act in ("ADD_PARTITION", "CREATE_PARTITION"):
        return "IF NOT EXISTS" in str(executed_sql or step.sql or "").upper()
    return False


def _compute_retry_backoff_sec(attempt_idx: int) -> float:
    base = _RETRY_BASE_DELAYS[min(max(0, attempt_idx), len(_RETRY_BASE_DELAYS) - 1)]
    jitter = random.uniform(0.0, max(0.0, float(_RETRY_JITTER_MAX))) if _RETRY_JITTER_MAX > 0 else 0.0
    return max(0.0, float(base) + jitter)


def _sleep_retry_backoff(
    attempt_idx: int,
    *,
    cancel_event: Optional[threading.Event] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> bool:
    """可中断的指数退避等待；返回 True 表示在等待期间收到取消信号."""
    delay = _compute_retry_backoff_sec(attempt_idx)
    if delay <= 0:
        return bool((cancel_event is not None and cancel_event.is_set()) or (cancel_check and cancel_check()))
    deadline = time.monotonic() + delay
    while True:
        if (cancel_event is not None and cancel_event.is_set()) or (cancel_check and cancel_check()):
            return True
        rem = deadline - time.monotonic()
        if rem <= 0:
            return False
        slice_sec = min(0.1, rem)
        if cancel_event is not None:
            if cancel_event.wait(timeout=slice_sec):
                return True
        else:
            time.sleep(slice_sec)


def _fn_supports_kw(fn: Any, kw: str) -> bool:
    target = getattr(fn, "side_effect", None)
    check_fn = target if callable(target) else fn
    try:
        sig = inspect.signature(check_fn)
    except (TypeError, ValueError):
        return False
    for p in sig.parameters.values():
        if p.kind == inspect.Parameter.VAR_KEYWORD:
            return True
        if p.name == kw and p.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


class _LiveProgressStore:
    """线程安全的轻量级实时执行进度缓存（供前端苹果风环形总体进度与按日进度轨道轮询）."""

    def __init__(self, max_entries: int = 64) -> None:
        self._lock = threading.Lock()
        self._max_entries = max_entries
        self._items: Dict[str, Dict[str, Any]] = {}

    def init_run(
        self,
        key: str,
        *,
        run_id: str,
        connection_name: str,
        days: List[str],
        tables: List[str],
        requested_concurrency: int = 1,
        concurrency: int = 1,
        concurrency_note: str = "",
    ) -> None:
        if not key:
            return
        total_days = max(1, len(days))
        total_steps = max(1, len(tables) * total_days)
        now = time.monotonic()
        req_c = max(1, int(requested_concurrency or 1))
        eff_c = max(1, int(concurrency or 1))
        with self._lock:
            if len(self._items) >= self._max_entries:
                oldest = sorted(self._items.items(), key=lambda kv: kv[1].get("_ts", 0.0))
                for k, _ in oldest[: max(1, len(self._items) - self._max_entries + 1)]:
                    self._items.pop(k, None)
            self._items[key] = {
                "_ts": now,
                "_started_mono": now,
                "task_id": key,
                "run_id": run_id,
                "connection_name": connection_name,
                "status": "RUNNING",
                "percent": 5,
                "total_steps": total_steps,
                "done_steps": 0,
                "days": list(days),
                "requested_concurrency": req_c,
                "concurrency": eff_c,
                "concurrency_note": str(concurrency_note or ""),
                "active_workers": 0,
                "active_tables": [],
                "active_table_idx": 0,
                "active_table": tables[0] if tables else "",
                "active_day": days[0] if days else "",
                "active_day_idx": 0,
                "active_stage": "初始化",
                "tables": [
                    {
                        "fq_name": fq,
                        "status": "PENDING",
                        "days_done": 0,
                        "total_days": len(days),
                        "current_day": "",
                        "stage": "",
                        "inserted_rows": 0,
                        "deleted_rows": 0,
                        "duration_ms": 0,
                        "message": "",
                    }
                    for fq in tables
                ],
            }

    def update(
        self,
        key: str,
        *,
        percent: Optional[int] = None,
        done_steps: Optional[int] = None,
        done_steps_delta: int = 0,
        active_table_idx: Optional[int] = None,
        active_table: Optional[str] = None,
        active_day: Optional[str] = None,
        active_day_idx: Optional[int] = None,
        active_stage: Optional[str] = None,
        table_idx: Optional[int] = None,
        table_patch: Optional[Dict[str, Any]] = None,
        status: Optional[str] = None,
    ) -> None:
        if not key:
            return
        with self._lock:
            rec = self._items.get(key)
            if not rec:
                return
            rec["_ts"] = time.monotonic()
            total_steps = max(1, int(rec.get("total_steps") or 1))
            cur_done = int(rec.get("done_steps") or 0)
            cur_pct = int(rec.get("percent") or 0)

            steps_changed = False
            if done_steps_delta:
                delta = int(done_steps_delta)
                if delta > 0:
                    rec["done_steps"] = min(total_steps, cur_done + delta)
                    steps_changed = True
            if done_steps is not None:
                rec["done_steps"] = max(int(rec.get("done_steps") or 0), max(0, int(done_steps)))
                steps_changed = True

            if percent is not None:
                rec["percent"] = max(cur_pct, max(0, min(100, int(percent))))
            elif steps_changed:
                computed_pct = min(95, 10 + int(85 * int(rec["done_steps"]) / total_steps))
                rec["percent"] = max(cur_pct, computed_pct)

            if active_table_idx is not None:
                rec["active_table_idx"] = int(active_table_idx)
            if active_table is not None:
                rec["active_table"] = str(active_table)
            if active_day is not None:
                rec["active_day"] = str(active_day)
            if active_day_idx is not None:
                rec["active_day_idx"] = int(active_day_idx)
            if active_stage is not None:
                rec["active_stage"] = str(active_stage)
            if status is not None:
                rec["status"] = str(status)
            if table_idx is not None and table_patch and 0 <= table_idx < len(rec["tables"]):
                rec["tables"][table_idx].update(table_patch)

            running_entries = [
                (i, t) for i, t in enumerate(rec["tables"]) if t.get("status") == "RUNNING"
            ]
            rec["active_tables"] = [t["fq_name"] for _, t in running_entries]
            rec["active_workers"] = len(running_entries)
            if running_entries and rec.get("active_table") not in rec["active_tables"]:
                first_idx, first_t = running_entries[0]
                rec["active_table_idx"] = first_idx
                rec["active_table"] = first_t["fq_name"]
                if first_t.get("current_day"):
                    rec["active_day"] = first_t["current_day"]
                    if first_t["current_day"] in rec["days"]:
                        rec["active_day_idx"] = rec["days"].index(first_t["current_day"])
                if first_t.get("stage"):
                    rec["active_stage"] = first_t["stage"]

    def mark_terminal(self, key: str, status: str, message: str = "") -> None:
        clean_key = str(key or "").strip()
        if not clean_key:
            return
        term_status = str(status or "INTERRUPTED").strip().upper()
        term_msg = str(message or "").strip() or (
            "任务已取消" if term_status == "CANCELLED" else "任务已异常中断"
        )
        stage_label = (
            "已取消"
            if term_status == "CANCELLED"
            else ("已中断" if term_status == "INTERRUPTED" else f"结束 ({term_status})")
        )
        with self._lock:
            targets: List[Dict[str, Any]] = []
            direct = self._items.get(clean_key)
            if direct is not None:
                targets.append(direct)
            else:
                for rec in self._items.values():
                    if rec.get("run_id") == clean_key or rec.get("task_id") == clean_key:
                        targets.append(rec)
            now = time.monotonic()
            for rec in targets:
                if str(rec.get("status") or "").upper() != "RUNNING":
                    continue
                rec["_ts"] = now
                rec["status"] = term_status
                rec["percent"] = 100
                rec["active_stage"] = stage_label
                rec["active_tables"] = []
                rec["active_workers"] = 0
                for t in rec.get("tables") or []:
                    if str(t.get("status") or "").upper() in ("RUNNING", "PENDING"):
                        t["status"] = term_status
                        t["current_day"] = ""
                        t["stage"] = stage_label
                        t["message"] = term_msg

    def get(self, key: str) -> Optional[Dict[str, Any]]:
        if not key:
            return None
        with self._lock:
            rec = self._items.get(key)
            if not rec:
                return None
            elapsed_ms = int((time.monotonic() - float(rec.get("_started_mono", time.monotonic()))) * 1000)
            snap = {k: v for k, v in rec.items() if not k.startswith("_")}
            snap["elapsed_ms"] = max(0, elapsed_ms)
            snap["days"] = list(rec["days"])
            snap["active_tables"] = list(rec.get("active_tables") or [])
            snap["tables"] = [dict(t) for t in rec["tables"]]
            return snap


LIVE_PROGRESS_STORE = _LiveProgressStore()
register_progress_terminator(LIVE_PROGRESS_STORE.mark_terminal)

DEFAULT_OPTIONS: Dict[str, Any] = {
    "date_format_override": "auto",
    "skip_source_date": True,
    "skip_empty_source": True,
    "allow_partition_ops": True,
    "split_partition_mode": "auto_maxvalue_and_gap",  # auto_maxvalue_and_gap | maxvalue_only | always_split | disabled
    "update_global_index": True,
    "inceptor_write_mode": "auto",  # auto | insert_overwrite | acid_dml
    "inceptor_txn_type": "",
    "commit_mode": "auto",  # auto | per_table | per_day
    "verify_rowcount": "auto",  # auto | always | never | off
    "escape_underscore_in_patterns": True,
    "max_days": 90,
    "timeout_sec": 120,
    "continue_on_error": True,
    "retry_transient": True,
    "max_retries": 2,
    "concurrency": DEFAULT_CONCURRENCY,
    "sample_mode": "all",  # all | limit | percent
    "sample_limit": 0,
    "sample_percent": 10.0,
}


def _merge_options(raw_opts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    merged = dict(DEFAULT_OPTIONS)
    if isinstance(raw_opts, dict):
        for k, v in raw_opts.items():
            if v is not None:
                merged[k] = v
    merged["max_days"] = max(1, min(3660, int(merged.get("max_days") or 90)))
    merged["timeout_sec"] = max(10, min(3600, int(merged.get("timeout_sec") or 120)))
    merged["concurrency"] = normalize_concurrency(merged.get("concurrency"), default=DEFAULT_CONCURRENCY)
    merged["retry_transient"] = bool(merged.get("retry_transient", True))
    raw_mr = merged.get("max_retries")
    merged["max_retries"] = max(0, min(5, int(2 if raw_mr is None else raw_mr)))

    fmt_ov = str(merged.get("date_format_override") or "auto").strip()
    if fmt_ov not in _VALID_DATE_FORMATS:
        raise ValueError(f"非法日期格式选项 [{fmt_ov}]，可选: {', '.join(sorted(_VALID_DATE_FORMATS))}")
    merged["date_format_override"] = fmt_ov

    split_m = str(merged.get("split_partition_mode") or "auto_maxvalue_and_gap").strip().lower()
    if split_m not in _VALID_SPLIT_MODES:
        raise ValueError(f"非法 SPLIT 分区策略 [{split_m}]，可选: {', '.join(sorted(_VALID_SPLIT_MODES))}")
    merged["split_partition_mode"] = split_m

    inc_m = str(merged.get("inceptor_write_mode") or "auto").strip().lower()
    if inc_m not in _VALID_INCEPTOR_MODES:
        raise ValueError(f"非法 Inceptor 写入策略 [{inc_m}]，可选: {', '.join(sorted(_VALID_INCEPTOR_MODES))}")
    merged["inceptor_write_mode"] = inc_m

    cm = str(merged.get("commit_mode") or "auto").strip().lower()
    if cm not in _VALID_COMMIT_MODES:
        raise ValueError(f"非法事务提交粒度 [{cm}]，可选: {', '.join(sorted(_VALID_COMMIT_MODES))}")
    merged["commit_mode"] = cm

    vm = str(merged.get("verify_rowcount") or "auto").strip().lower()
    if vm not in _VALID_VERIFY_MODES:
        raise ValueError(f"非法行数核验策略 [{vm}]，可选: {', '.join(sorted(_VALID_VERIFY_MODES))}")
    merged["verify_rowcount"] = vm

    s_mode, s_limit, s_pct = parse_sampling_options(merged)
    merged["sample_mode"] = s_mode
    merged["sample_limit"] = s_limit
    merged["sample_percent"] = s_pct

    return merged


def _find_unmatched_rules(
    selected_tables: Sequence[str],
    table_patterns: str,
    matched: Sequence[Tuple[str, str]],
    *,
    default_schema: str,
    escape_underscore: bool,
) -> List[str]:
    """检测哪些显式填写/勾选的表名或通配规则未命中任何对象，避免静默忽略拼写错误."""
    unmatched: List[str] = []
    raw_items: List[Tuple[str, bool]] = [(s, False) for s in (selected_tables or ()) if str(s).strip()]
    for tok in re.split(r"[,，;\n]+", str(table_patterns or "")):
        t = tok.strip()
        if t:
            raw_items.append((t, True))
    for raw_tok, allow_wild in raw_items:
        sp, tp, is_wild = compile_table_rule(
            raw_tok, default_schema=default_schema, escape_underscore=(escape_underscore if allow_wild else True)
        )
        if not tp:
            continue
        eff_esc = True if (not allow_wild or not is_wild) else escape_underscore
        hit = any(
            pattern_matches(ms, sp or default_schema, escape_underscore=eff_esc)
            and pattern_matches(mt, tp, escape_underscore=eff_esc)
            for (ms, mt) in matched
        )
        if not hit and raw_tok not in unmatched:
            unmatched.append(raw_tok)
    return unmatched


def _format_duration_sec(ms: int) -> str:
    return f"{round(max(0, ms) / 1000.0, 2):.2f}s"


class CopyDateTool(BaseTool):
    """批量按日期切片复制/造数/补数系统引擎（全面覆盖 DWS / PostgreSQL / Inceptor ORC ACID & ArgoDB / 信创扩展）."""

    @property
    def descriptor(self) -> ToolDescriptor:
        return ToolDescriptor(
            tool_id="copy_date",
            name="批量日期数据复制",
            category=ToolCategory.DATA_OPS,
            version="1.5.0",
            summary=(
                "脱胎于 rdam.copy_date 存储过程，支持多表精确勾选/通配批量按日复制、区间/离散多日补数、"
                "行数上限 (LIMIT) 与按比例抽样减量复制、DWS ORA 兼容模式与 MAXVALUE/空洞 SPLIT 分区、"
                "星环 Inceptor ORC ACID 与 ArgoDB Holodesk 表、单表原子回滚与不可变审计账本。"
            ),
            status="active",
            supported_dialects=("DWS", "POSTGRESQL", "INCEPTOR", "ARGODB", "DM8", "KINGBASE_ORA", "OCEANBASE", "MYSQL", "SQLITE"),
            requires_write_access=True,
            supports_plan=True,
            supports_cancel=True,
            supports_retry=True,
            supports_ai_assist=True,
            capabilities=("single_connection", "partition_split", "orc_acid", "argodb_holodesk", "audit_ledger"),
        )

    def _validate_and_parse_inputs(
        self, params: Dict[str, Any]
    ) -> Tuple[str, List[str], str, str, datetime.date, ParsedTargetDates, Dict[str, Any], set[str]]:
        conn_id = str(params.get("connection_id") or "").strip()
        if not conn_id:
            raise ValueError("请先选择目标数据源连接")

        selected_tables = [str(t).strip() for t in (params.get("selected_tables") or []) if str(t).strip()]
        table_patterns = str(params.get("table_patterns") or "").strip()
        if not selected_tables and not table_patterns:
            raise ValueError("请在左侧目录树勾选至少一张表，或填写表名/通配符规则")

        date_column = clean_column_name_input(params.get("date_column") or "")
        if not date_column:
            raise ValueError("请填写日期字段名称 (date_column)")

        options = _merge_options(params.get("options"))
        src_date = parse_single_date(str(params.get("source_date") or ""))
        tgt_parsed = parse_target_dates(str(params.get("target_date") or ""), max_days=options["max_days"])

        exclude_set = {str(x).strip().lower() for x in (params.get("exclude_tables") or []) if str(x).strip()}
        return conn_id, selected_tables, table_patterns, date_column, src_date, tgt_parsed, options, exclude_set

    def _build_table_plan_entry(
        self,
        dialect: DialectAdapter,
        session: ManagedDbSession,
        meta: TableInspectMeta,
        src_date: datetime.date,
        tgt_parsed: ParsedTargetDates,
        options: Dict[str, Any],
    ) -> Dict[str, Any]:
        src_rows = 0
        src_count_failed = False
        if not meta.blockers and meta.date_column is not None:
            try:
                src_rows = dialect.count_rows_for_date(session, meta, src_date)
            except Exception as exc:
                if isinstance(exc, InterruptedError):
                    raise
                src_count_failed = True
                src_rows = -1
                if is_transport_broken_error(exc) or session.is_broken:
                    session.mark_broken(str(exc))
                    meta.warnings.append(f"源日行数探测超时或断连（已标记会话重连，不误判为空源）: {exc}")
                else:
                    meta.warnings.append(f"基准日行数统计失败: {exc}")

        effective_days = [
            d for d in tgt_parsed.dates if not (d == src_date and bool(options.get("skip_source_date", True)))
        ]
        strategy = dialect.describe_table_strategy(meta, effective_days or tgt_parsed.dates, options)
        s_mode, _s_limit, s_pct = parse_sampling_options(options)
        est_rows_per_day = estimate_sampled_rows(src_rows, options)

        warnings = list(meta.warnings)
        blockers = list(meta.blockers)

        if blockers:
            status = "BLOCKED"
        elif not effective_days:
            status = "SKIP"
            warnings.append("全部目标日期均与基准来源日重叠且已开启跳过来源日，无需变更")
        elif src_count_failed:
            status = "WARNING"
        elif src_rows == 0 and bool(options.get("skip_empty_source", True)):
            status = "SKIP"
            warnings.append(f"基准日 {src_date.isoformat()} 源数据为 0 行，已开启「空源自动跳过」保护")
        else:
            if src_rows == 0:
                warnings.append(f"基准日 {src_date.isoformat()} 源数据为 0 行，但已关闭空源保护，将清空目标区间")
            elif s_mode == "percent" and src_rows > 0 and (src_rows * (s_pct / 100.0)) < 1.0:
                warnings.append(
                    f"基准日仅 {src_rows} 行，按 {format_sample_percent(s_pct)}% 随机抽样可能出现 0 行结果"
                )
            status = "WARNING" if warnings else "READY"

        pinfo = meta.partition_info
        return {
            "schema_name": meta.schema_name,
            "table_name": meta.table_name,
            "fq_name": meta.fq_key,
            "object_type": meta.object_type,
            "storage_engine": meta.storage_engine,
            "is_transactional": meta.is_transactional,
            "date_column": meta.date_column.name if meta.date_column else "",
            "date_column_type": meta.date_column.raw_type if meta.date_column else "",
            "detected_date_format": meta.detected_date_format.value,
            "format_detection_source": meta.format_detection_source,
            "has_non_midnight_time": meta.has_non_midnight_time,
            "is_partitioned": pinfo.is_partitioned,
            "partition_strategy": pinfo.strategy,
            "partition_keys": pinfo.partition_keys,
            "date_col_is_partition_key": bool(pinfo.date_col_is_partition_key),
            "is_date_column_partition_key": bool(
                (meta.date_column is not None and meta.date_column.is_partition_key)
                or pinfo.date_col_is_partition_key
            ),
            "partition_count": len(pinfo.partitions),
            "has_maxvalue_partition": pinfo.has_maxvalue_partition,
            "has_global_index": pinfo.has_global_index,
            "pk_columns": meta.pk_columns,
            "source_row_count": src_rows,
            "estimated_rows_per_day": est_rows_per_day,
            "effective_target_days": len(effective_days),
            "strategy": strategy,
            "status": status,
            "warnings": warnings,
            "blockers": blockers,
        }

    def plan(
        self,
        ctx: Any,
        params: Dict[str, Any],
        *,
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """只读预检评估：解析物理表、探测类型与实际格式、分区安全边界、源日行数与主键/非 ACID 风险."""
        conn_id, selected_tables, table_patterns, date_column, src_date, tgt_parsed, options, exclude_set = (
            self._validate_and_parse_inputs(params)
        )
        prof_snap = get_connection_profile_snapshot(ctx, conn_id)
        if progress_cb:
            progress_cb(10, "连接探测", f"正在探测 {prof_snap['connection_name']} 方言与目标物理表...", 0, 1)

        ro_timeout = max(60, min(300, int(options["timeout_sec"])))
        with open_readonly_session(ctx, conn_id, timeout_sec=ro_timeout) as session:
            dialect = create_dialect_adapter(
                prof_snap["db_type"], default_schema=prof_snap["default_schema"], session=session
            )
            cur_schema = dialect.get_current_schema(session)
            matched_all = dialect.resolve_tables(
                session,
                selected_tables=selected_tables,
                table_patterns=table_patterns,
                escape_underscore=bool(options.get("escape_underscore_in_patterns", True)),
            )
            unmatched_rules = _find_unmatched_rules(
                selected_tables,
                table_patterns,
                matched_all,
                default_schema=cur_schema,
                escape_underscore=bool(options.get("escape_underscore_in_patterns", True)),
            )
            matched = matched_all
            if exclude_set:
                matched = [
                    (s, t)
                    for (s, t) in matched
                    if (f"{s}.{t}".lower() not in exclude_set and t.lower() not in exclude_set)
                ]

            caps = dialect.capabilities.to_dict()
            default_commit_mode = dialect.capabilities.default_commit_mode
            sql_compat = dialect.sql_compatibility

        total = len(matched)
        req_conc = int(options["concurrency"])
        plan_workers, _plan_conc_note = resolve_effective_concurrency(
            req_conc,
            db_type=prof_snap["db_type"],
            item_count=total,
            writable=False,
        )
        exec_eff_conc, exec_conc_note = resolve_effective_concurrency(
            req_conc,
            db_type=prof_snap["db_type"],
            item_count=total,
            writable=True,
        )

        if progress_cb:
            conc_tag = f"（{plan_workers} 线程并行）" if plan_workers > 1 else ""
            progress_cb(
                25,
                "元数据巡检",
                f"命中 {total} 张物理表，开始探测字段格式与分区边界{conc_tag}...",
                0,
                max(1, total),
            )

        table_entries: List[Dict[str, Any]] = []
        if matched:
            plan_cancel_lock = threading.Lock()
            plan_cancelled = threading.Event()
            prog_lock = threading.Lock()
            done_cnt = 0
            worker_local = threading.local()

            def _check_plan_cancel() -> bool:
                if plan_cancelled.is_set():
                    return True
                if cancel_check is None:
                    return False
                with plan_cancel_lock:
                    if plan_cancelled.is_set():
                        return True
                    if cancel_check():
                        plan_cancelled.set()
                        return True
                return False

            def _make_plan_error_entry(sch: str, tbl: str, exc: Exception) -> Dict[str, Any]:
                fq = f"{sch}.{tbl}" if sch else tbl
                reason = (
                    f"源日元数据探测超时或断连（已标记会话重连）: {exc}"
                    if is_transport_broken_error(exc)
                    else f"元数据探测失败: {exc}"
                )
                return {
                    "schema_name": sch,
                    "table_name": tbl,
                    "fq_name": fq,
                    "object_type": "TABLE",
                    "storage_engine": "UNKNOWN",
                    "is_transactional": False,
                    "date_column": "",
                    "date_column_type": "",
                    "detected_date_format": "",
                    "format_detection_source": "error",
                    "has_non_midnight_time": False,
                    "is_partitioned": False,
                    "partition_strategy": "none",
                    "partition_keys": [],
                    "date_col_is_partition_key": False,
                    "is_date_column_partition_key": False,
                    "partition_count": 0,
                    "has_maxvalue_partition": False,
                    "has_global_index": False,
                    "pk_columns": [],
                    "source_row_count": -1,
                    "effective_target_days": len(tgt_parsed.dates),
                    "strategy": "阻断（无法执行）",
                    "status": "BLOCKED",
                    "warnings": [],
                    "blockers": [reason],
                }

            def _inspect_worker(_idx: int, item: Tuple[str, str], session: ManagedDbSession) -> Optional[Dict[str, Any]]:
                nonlocal done_cnt
                if should_stop(_check_plan_cancel, plan_cancelled):
                    return None
                sch, tbl = item
                try:
                    if getattr(worker_local, "session", None) is not session:
                        worker_local.dialect = create_dialect_adapter(
                            prof_snap["db_type"], default_schema=prof_snap["default_schema"], session=session
                        )
                        worker_local.session = session
                    w_dialect: DialectAdapter = worker_local.dialect
                    meta = w_dialect.inspect_table(session, sch, tbl, date_column, src_date, options)
                    entry = self._build_table_plan_entry(w_dialect, session, meta, src_date, tgt_parsed, options)
                except Exception as exc:
                    if isinstance(exc, InterruptedError) or plan_cancelled.is_set() or _check_plan_cancel():
                        plan_cancelled.set()
                        return None
                    if is_transport_broken_error(exc) or session.is_broken:
                        session.mark_broken(str(exc))
                    entry = _make_plan_error_entry(sch, tbl, exc)
                with prog_lock:
                    done_cnt += 1
                    cur_done = done_cnt
                if progress_cb:
                    pct = 25 + int(70 * cur_done / max(1, total))
                    progress_cb(pct, "逐表预检", f"[{cur_done}/{total}] 巡检 {sch}.{tbl}", cur_done, total)
                return entry

            def _on_plan_worker_error(_idx: int, item: Tuple[str, str], exc: Exception) -> Optional[Dict[str, Any]]:
                if isinstance(exc, InterruptedError) or plan_cancelled.is_set() or _check_plan_cancel():
                    plan_cancelled.set()
                    return None
                return _make_plan_error_entry(item[0], item[1], exc)

            raw_entries = run_parallel_with_sessions(
                matched,
                max_workers=plan_workers,
                session_factory=lambda: open_readonly_session(ctx, conn_id, timeout_sec=ro_timeout),
                worker_fn=_inspect_worker,
                stop_event=plan_cancelled,
                on_worker_error=_on_plan_worker_error,
                worker_local=worker_local,
            )
            if plan_cancelled.is_set():
                raise RuntimeError("预检任务已被用户取消")
            table_entries = [entry for entry in raw_entries if entry is not None]

        overlap = src_date in tgt_parsed.dates
        ready_cnt = sum(1 for r in table_entries if r["status"] == "READY")
        warn_cnt = sum(1 for r in table_entries if r["status"] == "WARNING")
        skip_cnt = sum(1 for r in table_entries if r["status"] == "SKIP")
        block_cnt = sum(1 for r in table_entries if r["status"] == "BLOCKED")

        global_warnings: List[str] = []
        if overlap:
            if options.get("skip_source_date", True):
                global_warnings.append(
                    f"基准来源日 {src_date.isoformat()} 落入目标区间，执行时将自动跳过来源日以防止源数据自毁。"
                )
            else:
                global_warnings.append(
                    f"高危告警：基准来源日 {src_date.isoformat()} 落入目标区间且已关闭「自动跳过来源日」，可能清空源日数据！"
                )
        if tgt_parsed.swapped_ranges:
            global_warnings.append(f"检测到起止日期倒序，已自动调换：{'; '.join(tgt_parsed.swapped_ranges)}")
        if unmatched_rules:
            global_warnings.append(
                f"以下规则未命中任何库表对象（请核查表名拼写、Schema 或权限）：{', '.join(unmatched_rules[:10])}"
            )
        if total == 0:
            global_warnings.append("未命中任何有效物理表，请检查表名、通配符规则或 Schema 权限。")

        eff_commit = (
            default_commit_mode
            if str(options.get("commit_mode") or "auto") == "auto"
            else str(options.get("commit_mode"))
        )

        if progress_cb:
            progress_cb(100, "预检完成", f"命中 {total} 表（就绪 {ready_cnt} / 告警 {warn_cnt} / 跳过 {skip_cnt} / 阻断 {block_cnt}）", total, total)

        return {
            "ok": True,
            "tool_id": self.descriptor.tool_id,
            "connection": prof_snap,
            "db_type": prof_snap["db_type"],
            "sql_compatibility": sql_compat,
            "dialect": caps,
            "effective_commit_mode": eff_commit,
            "requested_concurrency": req_conc,
            "effective_concurrency": int(exec_eff_conc),
            "concurrency_note": exec_conc_note,
            "sampling": build_sampling_summary(options),
            "source_date": src_date.isoformat(),
            "target_dates": [d.isoformat() for d in tgt_parsed.dates],
            "target_range_display": tgt_parsed.display_range(),
            "total_days": tgt_parsed.total_days,
            "source_date_overlap": overlap,
            "swapped_ranges": tgt_parsed.swapped_ranges,
            "unmatched_rules": unmatched_rules,
            "global_warnings": global_warnings,
            "tables": table_entries,
            "summary": {
                "matched": total,
                "ready": ready_cnt,
                "warning": warn_cnt,
                "skip": skip_cnt,
                "blocked": block_cnt,
                "executable": ready_cnt + warn_cnt,
            },
        }

    def execute(
        self,
        ctx: Any,
        params: Dict[str, Any],
        *,
        task_id: str = "",
        progress_cb: Optional[Callable[..., None]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> Dict[str, Any]:
        """直接执行批量日期复制（无需逐条 SQL 审查），全流程写入不可变审计账本."""
        t_start = time.perf_counter()
        conn_id, selected_tables, table_patterns, date_column, src_date, tgt_parsed, options, exclude_set = (
            self._validate_and_parse_inputs(params)
        )
        parent_run_id = str(params.get("parent_run_id") or "").strip()
        prof_snap = get_connection_profile_snapshot(ctx, conn_id)
        audit = AuditService(ctx.store)

        if progress_cb:
            progress_cb(5, "初始化", f"正在解析 {prof_snap['connection_name']} 目标表与并发锁...", 0, 1)

        # 第 1 步：只读解析最终命中表清单，并在加锁前检查并发写冲突
        ro_exec_timeout = max(60, min(300, int(options["timeout_sec"])))
        with open_readonly_session(ctx, conn_id, timeout_sec=ro_exec_timeout) as ro_sess:
            ro_dialect = create_dialect_adapter(
                prof_snap["db_type"], default_schema=prof_snap["default_schema"], session=ro_sess
            )
            matched = ro_dialect.resolve_tables(
                ro_sess,
                selected_tables=selected_tables,
                table_patterns=table_patterns,
                escape_underscore=bool(options.get("escape_underscore_in_patterns", True)),
            )
            if exclude_set:
                matched = [
                    (s, t)
                    for (s, t) in matched
                    if (f"{s}.{t}".lower() not in exclude_set and t.lower() not in exclude_set)
                ]
            caps_snapshot = ro_dialect.capabilities.to_dict()
            supports_sp = ro_dialect.capabilities.supports_savepoint
            dialect_display = ro_dialect.capabilities.display_name or prof_snap["db_type"]
            default_commit_mode = ro_dialect.capabilities.default_commit_mode
            supports_dml_rollback = ro_dialect.capabilities.supports_dml_rollback

        raw_cm = str(options.get("commit_mode") or "auto").lower()
        if raw_cm == "auto":
            eff_commit_mode = default_commit_mode
        elif raw_cm == "per_table" and not supports_dml_rollback:
            eff_commit_mode = "per_day"
        else:
            eff_commit_mode = raw_cm

        req_conc = int(options["concurrency"])
        eff_workers, conc_note = resolve_effective_concurrency(
            req_conc,
            db_type=prof_snap["db_type"],
            item_count=len(matched),
            writable=True,
        )

        fq_list = [f"{s}.{t}" if s else t for (s, t) in matched]

        # 先准备 run_id，安全清理失活/中止中旧锁并获取表级写互斥锁后再创建 RUNNING 主单（真冲突时拦截）
        run_id = f"RUN-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        prog_key = str(task_id or run_id).strip()
        task_progress = getattr(ctx, "task_progress", None)
        acquired_locks = acquire_table_locks_safely(
            ctx.store,
            conn_id,
            fq_list,
            run_id,
            task_progress=task_progress,
        )

        with RunLifecycleGuard(
            store=ctx.store,
            run_id=run_id,
            task_id=prog_key,
            tool_id=self.descriptor.tool_id,
            connection_id=conn_id,
            tables=fq_list,
            task_progress=task_progress,
            cancel_check=cancel_check,
            acquired_locks=acquired_locks,
        ) as guard:
            audit.create_run(
                run_id=run_id,
                tool_id=self.descriptor.tool_id,
                tool_version=self.descriptor.version,
                connection_id=conn_id,
                connection_name=prof_snap["connection_name"],
                db_type=prof_snap["db_type"],
                connection_target_snapshot=prof_snap["target_snapshot"],
                params={
                    "connection_id": conn_id,
                    "selected_tables": selected_tables,
                    "table_patterns": table_patterns,
                    "exclude_tables": sorted(exclude_set),
                    "date_column": date_column,
                    "source_date": src_date.isoformat(),
                    "target_date": tgt_parsed.raw_expression,
                    "target_range_display": tgt_parsed.display_range(),
                    "total_days": tgt_parsed.total_days,
                },
                options=options,
                plan_snapshot={
                    "matched_tables": fq_list,
                    "dialect": caps_snapshot,
                    "requested_concurrency": req_conc,
                    "effective_concurrency": eff_workers,
                    "concurrency_note": conc_note,
                    "sampling": build_sampling_summary(options),
                },
                task_id=prog_key,
                parent_run_id=parent_run_id,
            )

            seq_lock = threading.Lock()
            seq = 0
            succ_tables = 0
            fail_tables = 0
            skip_tables = 0
            total_del_rows = 0
            total_ins_rows = 0
            total_trunc_parts = 0
            total_add_parts = 0
            total_split_parts = 0
            table_results: List[Dict[str, Any]] = []
            report_lines: List[str] = []
            cancelled = False
            fatal_err = ""
            day_strs = [d.isoformat() for d in tgt_parsed.dates]
            LIVE_PROGRESS_STORE.init_run(
                prog_key,
                run_id=run_id,
                connection_name=prof_snap["connection_name"],
                days=day_strs,
                tables=fq_list,
                requested_concurrency=req_conc,
                concurrency=eff_workers,
                concurrency_note=conc_note,
            )

            def _next_seq() -> int:
                nonlocal seq
                with seq_lock:
                    seq += 1
                    return seq

            total_tables = len(matched)
            total_ops = max(1, total_tables * max(1, tgt_parsed.total_days))
            verify_mode = str(options.get("verify_rowcount") or "auto").lower()
            continue_on_error = bool(options.get("continue_on_error", True))
            retry_transient = bool(options.get("retry_transient", True))
            max_retries = int(options.get("max_retries", 2))

            stop_event = threading.Event()
            cancel_flag = threading.Event()
            fail_fast_flag = threading.Event()
            cancel_lock = threading.Lock()
            results_lock = threading.Lock()
            progress_lock = threading.Lock()
            worker_local = threading.local()

            slot_outcomes: List[Optional[Dict[str, Any]]] = [None] * total_tables
            started_indices: set[int] = set()
            completed_ops = 0
            completed_tables = 0
            last_pct = 10

            class _RetryWholeDaySignal(Exception):
                """内部控制信号：触发当日从清理步骤重跑以规避裸 INSERT 重复写入."""

            def _check_user_cancel() -> bool:
                if cancel_flag.is_set():
                    return True
                if guard.handle.cancel_event.is_set() or guard.handle.reclaimed:
                    cancel_flag.set()
                    stop_event.set()
                    return True
                with cancel_lock:
                    if cancel_flag.is_set():
                        return True
                    if guard.is_cancelled():
                        cancel_flag.set()
                        stop_event.set()
                        return True
                return False

            def _emit_progress(
                stage: str,
                detail: str,
                *,
                ops_delta: int = 0,
                table_done_delta: int = 0,
            ) -> None:
                nonlocal completed_ops, completed_tables, last_pct
                guard.touch()
                with progress_lock:
                    if ops_delta > 0:
                        completed_ops = min(total_ops, completed_ops + ops_delta)
                    if table_done_delta > 0:
                        completed_tables = min(total_tables, completed_tables + table_done_delta)
                    pct = max(last_pct, min(95, 10 + int(85 * completed_ops / total_ops)))
                    last_pct = pct
                    cur_tables = completed_tables
                if progress_cb:
                    progress_cb(pct, stage, detail, cur_tables, total_tables)

            def _on_hs2_progress(info: Dict[str, Any]) -> None:
                """接收 HiveServer2 异步轮询心跳，持续刷新 RunLifecycleGuard 与 Step 3 实时状态."""
                guard.touch()
                if not isinstance(info, dict):
                    return
                now_m = time.monotonic()
                state_name = str(info.get("state") or "RUNNING").strip().upper()
                last_m = float(getattr(worker_local, "last_hb_ui_mono", 0.0) or 0.0)
                prev_st = str(getattr(worker_local, "last_hb_state", "") or "")
                if (now_m - last_m) < 0.4 and state_name == prev_st:
                    return
                worker_local.last_hb_ui_mono = now_m
                worker_local.last_hb_state = state_name
                elapsed_s = max(0, int(round(float(info.get("elapsed_sec") or 0.0))))
                act_ctx = getattr(worker_local, "active_ctx", None) or {}
                base_stage = str(act_ctx.get("stage") or "按日复制")
                live_stage = f"{base_stage} · HS2 {state_name} ({elapsed_s}s)"
                t_idx_val = act_ctx.get("idx")
                LIVE_PROGRESS_STORE.update(
                    prog_key,
                    active_stage=live_stage,
                    table_idx=t_idx_val if isinstance(t_idx_val, int) else None,
                    table_patch={"stage": live_stage} if isinstance(t_idx_val, int) else None,
                )

            @contextlib.contextmanager
            def _open_worker_writable_session():
                base_kw: Dict[str, Any] = {
                    "timeout_sec": options["timeout_sec"],
                    "supports_savepoint": supports_sp,
                    "run_handle": guard.handle,
                }
                open_kw = dict(base_kw)
                if _fn_supports_kw(open_writable_session, "cancel_event"):
                    open_kw["cancel_event"] = guard.handle.cancel_event
                if _fn_supports_kw(open_writable_session, "progress_cb"):
                    open_kw["progress_cb"] = _on_hs2_progress
                try:
                    cm = open_writable_session(ctx, conn_id, **open_kw)
                except TypeError as exc:
                    if ("cancel_event" in str(exc) or "progress_cb" in str(exc)) and open_kw != base_kw:
                        cm = open_writable_session(ctx, conn_id, **base_kw)
                    else:
                        raise
                with cm as sess:
                    set_cbs = getattr(sess, "set_callbacks", None)
                    if callable(set_cbs):
                        set_cbs(cancel_event=guard.handle.cancel_event, progress_cb=_on_hs2_progress)
                    yield sess

            def _record_outcome(idx: int, outcome: Dict[str, Any]) -> Dict[str, Any]:
                with results_lock:
                    slot_outcomes[idx] = outcome
                return outcome

            def _get_worker_state(session: ManagedDbSession) -> Tuple[DialectAdapter, set[str]]:
                if getattr(worker_local, "session", None) is not session:
                    worker_local.dialect = create_dialect_adapter(
                        prof_snap["db_type"], default_schema=prof_snap["default_schema"], session=session
                    )
                    worker_local.applied_session_sets = set()
                    worker_local.session = session
                return worker_local.dialect, worker_local.applied_session_sets

            def _reconnect_worker_session(
                cur_session: ManagedDbSession,
                cur_dialect: DialectAdapter,
                cur_applied: set[str],
            ) -> Tuple[ManagedDbSession, DialectAdapter, set[str]]:
                reconnect_fn = getattr(worker_local, "reconnect_session", None)
                if callable(reconnect_fn):
                    fresh_sess = reconnect_fn()
                    fresh_dialect, fresh_applied = _get_worker_state(fresh_sess)
                    return fresh_sess, fresh_dialect, fresh_applied
                return cur_session, cur_dialect, cur_applied

            def _execute_single_table(
                idx: int,
                item: Tuple[str, str],
                session: ManagedDbSession,
            ) -> Optional[Dict[str, Any]]:
                if should_stop(_check_user_cancel, stop_event):
                    return None

                sch, tbl = item
                t_idx = idx + 1
                fq_display = f"{sch}.{tbl}" if sch else tbl
                with results_lock:
                    started_indices.add(idx)

                tbl_t0 = time.perf_counter()
                tbl_del = 0
                tbl_ins = 0
                tbl_trunc = 0
                tbl_add = 0
                tbl_split = 0
                tbl_days_done = 0
                tbl_days_skipped = 0
                tbl_steps_emitted = 0
                tbl_verify_warnings = 0
                meta: Optional[TableInspectMeta] = None

                worker_local.active_ctx = {"idx": idx, "fq": fq_display, "stage": "探测元数据与分区"}
                LIVE_PROGRESS_STORE.update(
                    prog_key,
                    percent=10,
                    active_table_idx=idx,
                    active_table=fq_display,
                    active_day=day_strs[0] if day_strs else "",
                    active_day_idx=0,
                    active_stage="探测元数据与分区",
                    table_idx=idx,
                    table_patch={
                        "status": "RUNNING",
                        "current_day": "",
                        "stage": "探测元数据与分区",
                    },
                )
                _emit_progress("执行复制", f"[{t_idx}/{total_tables}] 准备处理 {fq_display}...")

                try:
                    dialect, applied_session_sets = _get_worker_state(session)

                    # 每次开始前重新探测该表实时元数据与分区边界（全链路位于单表 try 保护内，支持瞬态/断连有限重试）
                    inspect_attempts = (max_retries + 1) if retry_transient else 1
                    for ins_att in range(inspect_attempts):
                        try:
                            meta = dialect.inspect_table(session, sch, tbl, date_column, src_date, options)
                            break
                        except Exception as ins_exc:
                            if (
                                isinstance(ins_exc, InterruptedError)
                                or cancel_flag.is_set()
                                or guard.handle.cancel_event.is_set()
                                or guard.handle.reclaimed
                                or _check_user_cancel()
                            ):
                                cancel_flag.set()
                                stop_event.set()
                                raise
                            ins_broken = is_transport_broken_error(ins_exc) or session.is_broken
                            ins_trans = is_transient_cluster_error(ins_exc, db_type=prof_snap["db_type"])
                            if ins_broken:
                                session.mark_broken(str(ins_exc))
                            if retry_transient and ins_att < max_retries and (ins_broken or ins_trans):
                                audit.append_item(
                                    run_id=run_id,
                                    seq=_next_seq(),
                                    schema_name=sch,
                                    table_name=tbl,
                                    phase="PREPARE",
                                    action_type="INSPECT_RETRY",
                                    status="SKIPPED",
                                    error_message=f"元数据探测遭遇瞬态异常（第 {ins_att + 1}/{max_retries} 次重试）: {ins_exc}",
                                )
                                if _sleep_retry_backoff(
                                    ins_att,
                                    cancel_event=guard.handle.cancel_event,
                                    cancel_check=_check_user_cancel,
                                ):
                                    cancel_flag.set()
                                    stop_event.set()
                                    raise InterruptedError("任务已被用户取消") from ins_exc
                                if ins_broken:
                                    session, dialect, applied_session_sets = _reconnect_worker_session(
                                        session, dialect, applied_session_sets
                                    )
                                continue
                            raise

                    assert meta is not None

                    # 星环 Inceptor/ArgoDB 跨表引擎隔离：不同存储引擎（如 ORC_ACID <-> HIVE_NON_ACID）切换时重建干净会话，防止 transaction.type 等参数泄漏
                    if dialect.capabilities.dialect_id in ("INCEPTOR", "ARGODB"):
                        prev_engine = getattr(worker_local, "last_storage_engine", None)
                        if prev_engine is not None and prev_engine != meta.storage_engine:
                            session, dialect, applied_session_sets = _reconnect_worker_session(
                                session, dialect, applied_session_sets
                            )
                        worker_local.last_storage_engine = meta.storage_engine

                    if meta.blockers:
                        reason = "; ".join(meta.blockers)
                        tbl_ms = int((time.perf_counter() - tbl_t0) * 1000)
                        audit.append_item(
                            run_id=run_id,
                            seq=_next_seq(),
                            schema_name=sch,
                            table_name=tbl,
                            phase="PREPARE",
                            action_type="BLOCKED",
                            status="FAILED",
                            error_message=reason,
                        )
                        audit.append_item(
                            run_id=run_id,
                            seq=_next_seq(),
                            schema_name=sch,
                            table_name=tbl,
                            phase="TABLE_SUMMARY",
                            action_type="BLOCKED",
                            status="FAILED",
                            duration_ms=tbl_ms,
                            error_message=reason,
                        )
                        LIVE_PROGRESS_STORE.update(
                            prog_key,
                            done_steps_delta=tgt_parsed.total_days,
                            table_idx=idx,
                            table_patch={
                                "status": "FAILED",
                                "current_day": "",
                                "stage": "阻断失败",
                                "duration_ms": tbl_ms,
                                "message": reason,
                            },
                        )
                        _emit_progress(
                            "执行复制",
                            f"[{t_idx}/{total_tables}] {fq_display} 阻断失败",
                            ops_delta=tgt_parsed.total_days,
                            table_done_delta=1,
                        )
                        if not session.is_broken:
                            session.reset_idle_transaction()
                        outcome = _record_outcome(
                            idx,
                            {
                                "outcome": "FAILED",
                                "del_rows": 0,
                                "ins_rows": 0,
                                "trunc_parts": 0,
                                "add_parts": 0,
                                "split_parts": 0,
                                "table_result": {
                                    "fq_name": fq_display,
                                    "status": "FAILED",
                                    "storage_engine": meta.storage_engine,
                                    "date_format": meta.detected_date_format.value,
                                    "days_processed": 0,
                                    "days_skipped": tgt_parsed.total_days,
                                    "deleted_rows": 0,
                                    "inserted_rows": 0,
                                    "truncated_partitions": 0,
                                    "added_partitions": 0,
                                    "split_partitions": 0,
                                    "duration_ms": tbl_ms,
                                    "message": f"阻断失败: {reason}",
                                },
                                "report_line": f"❌ {fq_display} | 阻断失败: {reason}",
                            },
                        )
                        if not continue_on_error:
                            fail_fast_flag.set()
                            stop_event.set()
                        return outcome

                    # 空源日保护（同样纳入单表 try 保护与瞬态/断连有限重试）
                    src_cnt = 0
                    cnt_attempts = (max_retries + 1) if retry_transient else 1
                    for cnt_att in range(cnt_attempts):
                        try:
                            src_cnt = dialect.count_rows_for_date(session, meta, src_date)
                            break
                        except Exception as cnt_exc:
                            if (
                                isinstance(cnt_exc, InterruptedError)
                                or cancel_flag.is_set()
                                or guard.handle.cancel_event.is_set()
                                or guard.handle.reclaimed
                                or _check_user_cancel()
                            ):
                                cancel_flag.set()
                                stop_event.set()
                                raise
                            cnt_broken = is_transport_broken_error(cnt_exc) or session.is_broken
                            cnt_trans = is_transient_cluster_error(cnt_exc, db_type=prof_snap["db_type"])
                            if cnt_broken:
                                session.mark_broken(str(cnt_exc))
                            if retry_transient and cnt_att < max_retries and (cnt_broken or cnt_trans):
                                audit.append_item(
                                    run_id=run_id,
                                    seq=_next_seq(),
                                    schema_name=sch,
                                    table_name=tbl,
                                    phase="PREPARE",
                                    action_type="COUNT_RETRY",
                                    status="SKIPPED",
                                    error_message=f"基准日行数统计遭遇瞬态异常（第 {cnt_att + 1}/{max_retries} 次重试）: {cnt_exc}",
                                )
                                if _sleep_retry_backoff(
                                    cnt_att,
                                    cancel_event=guard.handle.cancel_event,
                                    cancel_check=_check_user_cancel,
                                ):
                                    cancel_flag.set()
                                    stop_event.set()
                                    raise InterruptedError("任务已被用户取消") from cnt_exc
                                if cnt_broken:
                                    session, dialect, applied_session_sets = _reconnect_worker_session(
                                        session, dialect, applied_session_sets
                                    )
                                    worker_local.last_storage_engine = meta.storage_engine
                                continue
                            raise

                    if not session.is_broken:
                        session.reset_idle_transaction()
                    if src_cnt == 0 and bool(options.get("skip_empty_source", True)):
                        reason = f"基准来源日 {src_date.isoformat()} 为 0 行（已启用空源跳过保护）"
                        tbl_ms = int((time.perf_counter() - tbl_t0) * 1000)
                        audit.append_item(
                            run_id=run_id,
                            seq=_next_seq(),
                            schema_name=sch,
                            table_name=tbl,
                            phase="SKIP",
                            action_type="EMPTY_SOURCE",
                            status="SKIPPED",
                            error_message=reason,
                        )
                        audit.append_item(
                            run_id=run_id,
                            seq=_next_seq(),
                            schema_name=sch,
                            table_name=tbl,
                            phase="TABLE_SUMMARY",
                            action_type="SKIP",
                            status="SKIPPED",
                            duration_ms=tbl_ms,
                            error_message=reason,
                        )
                        LIVE_PROGRESS_STORE.update(
                            prog_key,
                            done_steps_delta=tgt_parsed.total_days,
                            table_idx=idx,
                            table_patch={
                                "status": "SKIPPED",
                                "current_day": "",
                                "stage": "空源跳过",
                                "duration_ms": tbl_ms,
                                "message": reason,
                            },
                        )
                        _emit_progress(
                            "执行复制",
                            f"[{t_idx}/{total_tables}] {fq_display} 空源跳过",
                            ops_delta=tgt_parsed.total_days,
                            table_done_delta=1,
                        )
                        return _record_outcome(
                            idx,
                            {
                                "outcome": "SKIPPED",
                                "del_rows": 0,
                                "ins_rows": 0,
                                "trunc_parts": 0,
                                "add_parts": 0,
                                "split_parts": 0,
                                "table_result": {
                                    "fq_name": fq_display,
                                    "status": "SKIPPED",
                                    "storage_engine": meta.storage_engine,
                                    "date_format": meta.detected_date_format.value,
                                    "days_processed": 0,
                                    "days_skipped": tgt_parsed.total_days,
                                    "deleted_rows": 0,
                                    "inserted_rows": 0,
                                    "truncated_partitions": 0,
                                    "added_partitions": 0,
                                    "split_partitions": 0,
                                    "duration_ms": tbl_ms,
                                    "message": reason,
                                },
                                "report_line": f"⏭️ {fq_display} | 跳过: {reason}",
                            },
                        )

                    live_part_info = meta.partition_info.clone()
                    table_stopped = False

                    if eff_commit_mode == "per_table" and dialect.capabilities.supports_dml_rollback:
                        session.begin()

                    for d_idx, tgt_d in enumerate(tgt_parsed.dates, start=1):
                        if should_stop(_check_user_cancel, stop_event):
                            table_stopped = True
                            break

                        d_str = tgt_d.isoformat()
                        worker_local.active_ctx = {"idx": idx, "fq": fq_display, "stage": "按日复制"}
                        worker_local.last_hb_ui_mono = 0.0
                        LIVE_PROGRESS_STORE.update(
                            prog_key,
                            active_table_idx=idx,
                            active_table=fq_display,
                            active_day=d_str,
                            active_day_idx=d_idx - 1,
                            active_stage="按日复制",
                            table_idx=idx,
                            table_patch={
                                "status": "RUNNING",
                                "current_day": d_str,
                                "stage": "按日复制",
                                "days_done": tbl_days_done,
                                "inserted_rows": tbl_ins,
                                "deleted_rows": tbl_del,
                            },
                        )
                        _emit_progress(
                            "按日复制",
                            f"[{t_idx}/{total_tables}] {fq_display} ({d_idx}/{tgt_parsed.total_days}: {d_str})",
                        )

                        if tgt_d == src_date and bool(options.get("skip_source_date", True)):
                            tbl_days_skipped += 1
                            tbl_steps_emitted += 1
                            audit.append_item(
                                run_id=run_id,
                                seq=_next_seq(),
                                schema_name=sch,
                                table_name=tbl,
                                target_date=d_str,
                                phase="SKIP",
                                action_type="SKIP_SOURCE_DATE",
                                status="SKIPPED",
                                error_message="目标日与基准来源日相同，已自动跳过防自毁",
                            )
                            LIVE_PROGRESS_STORE.update(
                                prog_key,
                                done_steps_delta=1,
                                table_idx=idx,
                                table_patch={
                                    "current_day": d_str,
                                    "stage": "跳过来源日",
                                    "duration_ms": int((time.perf_counter() - tbl_t0) * 1000),
                                },
                            )
                            _emit_progress(
                                "按日复制",
                                f"[{t_idx}/{total_tables}] {fq_display} 跳过来源日 {d_str}",
                                ops_delta=1,
                            )
                            continue

                        if eff_commit_mode == "per_day" and dialect.capabilities.supports_dml_rollback:
                            session.begin()

                        pre_day_part_info = live_part_info.clone()
                        day_max_attempts = (max_retries + 1) if (retry_transient and not session.in_transaction) else 1
                        day_insert_rc_unreliable = False
                        day_del = 0
                        day_ins = 0
                        day_trunc = 0
                        day_add = 0
                        day_split = 0

                        for day_attempt in range(day_max_attempts):
                            if day_attempt > 0:
                                live_part_info = pre_day_part_info.clone()
                            day_insert_rc_unreliable = False
                            day_del = 0
                            day_ins = 0
                            day_trunc = 0
                            day_add = 0
                            day_split = 0

                            steps = dialect.build_day_steps(meta, live_part_info, src_date, tgt_d, options)
                            day_has_safe_cleanup = any(
                                st.action_type in _CLEANUP_RETRY_ACTIONS for st in steps
                            )
                            day_prep_sets = [st for st in steps if st.action_type == "SET_SESSION"]

                            try:
                                for st_idx, step in enumerate(steps, start=1):
                                    # 同一写入会话内对已生效的 SET_SESSION 去重，避免多日区间重复执行与审计冗余
                                    if step.action_type == "SET_SESSION":
                                        norm_set = step.sql.strip().lower()
                                        if norm_set in applied_session_sets:
                                            continue

                                    cur_step = step
                                    executed_sql = cur_step.sql
                                    action_type = cur_step.action_type
                                    res = None
                                    step_retry_count = 0
                                    recover_round = 0

                                    while True:
                                        executed_sql = cur_step.sql
                                        action_type = cur_step.action_type
                                        try:
                                            if cur_step.fallback_sql:
                                                use_sp = bool(
                                                    cur_step.use_savepoint and session.in_transaction and supports_sp
                                                )
                                                sp_name = f"sp_tk_{t_idx}_{d_idx}_{st_idx}_{recover_round}"
                                                try:
                                                    if use_sp:
                                                        with session.savepoint(sp_name):
                                                            res = session.execute(cur_step.sql)
                                                    else:
                                                        res = session.execute(cur_step.sql)
                                                except Exception as prim_exc:
                                                    # 取消 / 网络断连 / 瞬态集群锁争用绝不可误走 fallback_sql 降级！
                                                    if (
                                                        isinstance(prim_exc, InterruptedError)
                                                        or cancel_flag.is_set()
                                                        or guard.handle.cancel_event.is_set()
                                                        or guard.handle.reclaimed
                                                        or is_transport_broken_error(prim_exc)
                                                        or session.is_broken
                                                        or is_transient_cluster_error(
                                                            prim_exc, db_type=prof_snap["db_type"]
                                                        )
                                                    ):
                                                        raise
                                                    if not use_sp and session.in_transaction:
                                                        # 事务内无 SAVEPOINT 时无法安全降级（PG/DWS 事务已污染），直接抛出由外层回滚
                                                        raise
                                                    audit.append_item(
                                                        run_id=run_id,
                                                        seq=_next_seq(),
                                                        schema_name=sch,
                                                        table_name=tbl,
                                                        target_date=d_str,
                                                        phase=cur_step.phase,
                                                        action_type=f"{cur_step.action_type}_FALLBACK",
                                                        status="SKIPPED",
                                                        executed_sql=cur_step.sql,
                                                        error_message=(
                                                            f"{'SAVEPOINT 回退并' if use_sp else '主语句受限，自动'}降级为 "
                                                            f"{cur_step.fallback_action_type or 'DELETE'}: {prim_exc}"
                                                        ),
                                                    )
                                                    executed_sql = cur_step.fallback_sql
                                                    action_type = cur_step.fallback_action_type or "DELETE"
                                                    res = session.execute(executed_sql)
                                            else:
                                                res = session.execute(cur_step.sql)
                                            break
                                        except Exception as step_exc:
                                            if (
                                                isinstance(step_exc, InterruptedError)
                                                or cancel_flag.is_set()
                                                or guard.handle.cancel_event.is_set()
                                                or guard.handle.reclaimed
                                            ):
                                                cancel_flag.set()
                                                stop_event.set()
                                                raise

                                            step_broken = is_transport_broken_error(step_exc) or session.is_broken
                                            step_transient = is_transient_cluster_error(
                                                step_exc, db_type=prof_snap["db_type"]
                                            )
                                            if step_broken:
                                                session.mark_broken(str(step_exc))

                                            if step_broken or step_transient:
                                                if (
                                                    retry_transient
                                                    and not session.in_transaction
                                                    and _is_step_idempotent_for_retry(cur_step, executed_sql)
                                                    and step_retry_count < max_retries
                                                ):
                                                    audit.append_item(
                                                        run_id=run_id,
                                                        seq=_next_seq(),
                                                        schema_name=sch,
                                                        table_name=tbl,
                                                        target_date=d_str,
                                                        phase=cur_step.phase,
                                                        action_type=f"{action_type}_RETRY",
                                                        status="SKIPPED",
                                                        executed_sql=executed_sql,
                                                        error_message=(
                                                            f"幂等步骤遭遇{'断连超时' if step_broken else '集群瞬态锁/抖动'}"
                                                            f"（第 {step_retry_count + 1}/{max_retries} 次退避重试）: {step_exc}"
                                                        ),
                                                    )
                                                    if _sleep_retry_backoff(
                                                        step_retry_count,
                                                        cancel_event=guard.handle.cancel_event,
                                                        cancel_check=_check_user_cancel,
                                                    ):
                                                        cancel_flag.set()
                                                        stop_event.set()
                                                        raise InterruptedError("任务已被用户取消") from step_exc
                                                    if step_broken:
                                                        session, dialect, applied_session_sets = _reconnect_worker_session(
                                                            session, dialect, applied_session_sets
                                                        )
                                                        worker_local.last_storage_engine = meta.storage_engine
                                                        for ps in day_prep_sets:
                                                            if ps.sql.strip().lower() != executed_sql.strip().lower():
                                                                session.execute(ps.sql)
                                                                applied_session_sets.add(ps.sql.strip().lower())
                                                    step_retry_count += 1
                                                    continue

                                                # 严禁对非幂等 INSERT INTO 单独盲目重试；仅当日含清理步骤 (DELETE/TRUNCATE/DROP) 时重跑整日防重复写入
                                                if (
                                                    retry_transient
                                                    and not session.in_transaction
                                                    and cur_step.action_type == "INSERT"
                                                    and day_has_safe_cleanup
                                                    and day_attempt < max_retries
                                                ):
                                                    audit.append_item(
                                                        run_id=run_id,
                                                        seq=_next_seq(),
                                                        schema_name=sch,
                                                        table_name=tbl,
                                                        target_date=d_str,
                                                        phase=cur_step.phase,
                                                        action_type="DAY_RETRY",
                                                        status="SKIPPED",
                                                        executed_sql=executed_sql,
                                                        error_message=(
                                                            f"INSERT 遭遇{'断连超时' if step_broken else '集群瞬态锁/抖动'}，"
                                                            f"将从当日清理步骤重新执行防重复写入（第 {day_attempt + 1}/{max_retries} 次）: {step_exc}"
                                                        ),
                                                    )
                                                    if _sleep_retry_backoff(
                                                        day_attempt,
                                                        cancel_event=guard.handle.cancel_event,
                                                        cancel_check=_check_user_cancel,
                                                    ):
                                                        cancel_flag.set()
                                                        stop_event.set()
                                                        raise InterruptedError("任务已被用户取消") from step_exc
                                                    if step_broken:
                                                        session, dialect, applied_session_sets = _reconnect_worker_session(
                                                            session, dialect, applied_session_sets
                                                        )
                                                        worker_local.last_storage_engine = meta.storage_engine
                                                    raise _RetryWholeDaySignal() from step_exc

                                                audit.append_item(
                                                    run_id=run_id,
                                                    seq=_next_seq(),
                                                    schema_name=sch,
                                                    table_name=tbl,
                                                    target_date=d_str,
                                                    phase=cur_step.phase,
                                                    action_type=action_type,
                                                    status="FAILED",
                                                    executed_sql=executed_sql,
                                                    error_message=str(step_exc),
                                                )
                                                raise

                                            recovery = None
                                            if recover_round < 4 and not session.in_transaction:
                                                recovery = dialect.try_recover_step_error(
                                                    session, meta, cur_step, src_date, tgt_d, step_exc, options
                                                )
                                            if recovery is not None:
                                                prep_steps, retry_sql = recovery
                                                pending_preps = [
                                                    ps
                                                    for ps in (prep_steps or [])
                                                    if not (
                                                        ps.action_type == "SET_SESSION"
                                                        and ps.sql.strip().lower() in applied_session_sets
                                                    )
                                                ]
                                                if pending_preps or (
                                                    retry_sql and retry_sql.strip() != executed_sql.strip()
                                                ):
                                                    audit.append_item(
                                                        run_id=run_id,
                                                        seq=_next_seq(),
                                                        schema_name=sch,
                                                        table_name=tbl,
                                                        target_date=d_str,
                                                        phase=cur_step.phase,
                                                        action_type=f"{action_type}_RECOVER",
                                                        status="SKIPPED",
                                                        executed_sql=executed_sql,
                                                        error_message=f"触发自动兼容自愈并重试: {step_exc}",
                                                    )
                                                    executed_any_prep = False
                                                    for prep_step in pending_preps:
                                                        prep_sql = prep_step.sql
                                                        prep_act = prep_step.action_type
                                                        try:
                                                            if prep_step.fallback_sql:
                                                                try:
                                                                    prep_res = session.execute(prep_step.sql)
                                                                except Exception as p_exc:
                                                                    if (
                                                                        isinstance(p_exc, InterruptedError)
                                                                        or cancel_flag.is_set()
                                                                        or guard.handle.cancel_event.is_set()
                                                                        or is_transport_broken_error(p_exc)
                                                                        or session.is_broken
                                                                        or is_transient_cluster_error(
                                                                            p_exc, db_type=prof_snap["db_type"]
                                                                        )
                                                                    ):
                                                                        raise
                                                                    audit.append_item(
                                                                        run_id=run_id,
                                                                        seq=_next_seq(),
                                                                        schema_name=sch,
                                                                        table_name=tbl,
                                                                        target_date=d_str,
                                                                        phase=prep_step.phase,
                                                                        action_type=f"{prep_act}_FALLBACK",
                                                                        status="SKIPPED",
                                                                        executed_sql=prep_step.sql,
                                                                        error_message=f"自愈语句主语法受限，自动降级重试: {p_exc}",
                                                                    )
                                                                    prep_sql = prep_step.fallback_sql
                                                                    prep_act = prep_step.fallback_action_type or prep_act
                                                                    prep_res = session.execute(prep_sql)
                                                            else:
                                                                prep_res = session.execute(prep_step.sql)
                                                        except Exception as prep_exc:
                                                            audit.append_item(
                                                                run_id=run_id,
                                                                seq=_next_seq(),
                                                                schema_name=sch,
                                                                table_name=tbl,
                                                                target_date=d_str,
                                                                phase=prep_step.phase,
                                                                action_type=prep_act,
                                                                status="FAILED",
                                                                executed_sql=prep_sql,
                                                                error_message=str(prep_exc),
                                                            )
                                                            raise
                                                        executed_any_prep = True
                                                        if prep_act == "SET_SESSION":
                                                            applied_session_sets.add(prep_sql.strip().lower())
                                                            day_prep_sets.append(prep_step)
                                                        p_rc = prep_res.rowcount if prep_res.rowcount >= 0 else 0
                                                        if prep_act == "DELETE":
                                                            day_del += p_rc
                                                            day_has_safe_cleanup = True
                                                        elif prep_act == "TRUNCATE_PARTITION":
                                                            day_trunc += 1
                                                            day_has_safe_cleanup = True
                                                        elif prep_act in ("ADD_PARTITION", "CREATE_PARTITION"):
                                                            day_add += 1
                                                        elif prep_act == "SPLIT_PARTITION":
                                                            day_split += 1
                                                        audit.append_item(
                                                            run_id=run_id,
                                                            seq=_next_seq(),
                                                            schema_name=sch,
                                                            table_name=tbl,
                                                            target_date=d_str,
                                                            phase=prep_step.phase,
                                                            action_type=prep_act,
                                                            status="SUCCESS",
                                                            affected_rows=p_rc,
                                                            duration_ms=prep_res.elapsed_ms,
                                                            executed_sql=prep_sql,
                                                        )
                                                    next_act = action_type
                                                    if (
                                                        action_type == "INSERT_OVERWRITE"
                                                        and retry_sql.lstrip().upper().startswith("INSERT INTO")
                                                    ):
                                                        next_act = "INSERT"
                                                    same_sql = retry_sql.strip() == cur_step.sql.strip()
                                                    if executed_any_prep or retry_sql.strip() != executed_sql.strip():
                                                        cur_step = DayStepAction(
                                                            phase=cur_step.phase,
                                                            action_type=next_act,
                                                            sql=retry_sql,
                                                            description=cur_step.description,
                                                            use_savepoint=cur_step.use_savepoint if same_sql else False,
                                                            fallback_sql=cur_step.fallback_sql if same_sql else "",
                                                            fallback_action_type=(
                                                                cur_step.fallback_action_type if same_sql else ""
                                                            ),
                                                        )
                                                        recover_round += 1
                                                        continue

                                            audit.append_item(
                                                run_id=run_id,
                                                seq=_next_seq(),
                                                schema_name=sch,
                                                table_name=tbl,
                                                target_date=d_str,
                                                phase=cur_step.phase,
                                                action_type=action_type,
                                                status="FAILED",
                                                executed_sql=executed_sql,
                                                error_message=str(step_exc),
                                            )
                                            raise

                                    assert res is not None
                                    if action_type == "SET_SESSION":
                                        applied_session_sets.add(executed_sql.strip().lower())

                                    rc = res.rowcount if res.rowcount >= 0 else 0
                                    if action_type == "DELETE":
                                        day_del += rc
                                    elif action_type in ("INSERT", "INSERT_OVERWRITE"):
                                        if res.rowcount < 0 or not dialect.capabilities.rowcount_reliable:
                                            day_insert_rc_unreliable = True
                                        else:
                                            day_ins += rc
                                    elif action_type == "TRUNCATE_PARTITION":
                                        day_trunc += 1
                                    elif action_type in ("ADD_PARTITION", "CREATE_PARTITION"):
                                        day_add += 1
                                    elif action_type == "SPLIT_PARTITION":
                                        day_split += 1

                                    audit.append_item(
                                        run_id=run_id,
                                        seq=_next_seq(),
                                        schema_name=sch,
                                        table_name=tbl,
                                        target_date=d_str,
                                        phase=step.phase,
                                        action_type=action_type,
                                        status="SUCCESS",
                                        affected_rows=rc,
                                        duration_ms=res.elapsed_ms,
                                        executed_sql=executed_sql,
                                    )
                                break
                            except _RetryWholeDaySignal:
                                continue

                        # JDBC / Inceptor rowcount 不可靠或开启强制核验时，按目标日核验实际写入行数（off/never 跳过）
                        need_verify = (verify_mode == "always") or (
                            verify_mode == "auto" and day_insert_rc_unreliable
                        )
                        if need_verify and meta.date_column is not None:
                            v_t0 = time.perf_counter()
                            fq = dialect.format_fq_table(sch, tbl)
                            v_pred = dialect.format_date_predicate(
                                meta.date_column.name, tgt_d, meta.detected_date_format, meta.date_column.raw_type
                            )
                            v_sql = f"SELECT COUNT(1) FROM {fq} WHERE {v_pred}"
                            worker_local.active_ctx = {"idx": idx, "fq": fq_display, "stage": "行数复核"}
                            try:
                                verified_cnt = int(session.query_scalar(v_sql, default=0) or 0)
                                v_ms = int((time.perf_counter() - v_t0) * 1000)
                                if day_insert_rc_unreliable:
                                    day_ins += verified_cnt
                                audit.append_item(
                                    run_id=run_id,
                                    seq=_next_seq(),
                                    schema_name=sch,
                                    table_name=tbl,
                                    target_date=d_str,
                                    phase="VERIFY",
                                    action_type="VERIFY_COUNT",
                                    status="SUCCESS",
                                    affected_rows=verified_cnt,
                                    duration_ms=v_ms,
                                    executed_sql=v_sql,
                                )
                            except Exception as v_exc:
                                v_ms = int((time.perf_counter() - v_t0) * 1000)
                                if (
                                    isinstance(v_exc, InterruptedError)
                                    or cancel_flag.is_set()
                                    or guard.handle.cancel_event.is_set()
                                    or guard.handle.reclaimed
                                ):
                                    cancel_flag.set()
                                    stop_event.set()
                                    raise
                                is_inc = dialect.capabilities.dialect_id in ("INCEPTOR", "ARGODB")
                                v_broken = is_transport_broken_error(v_exc) or session.is_broken
                                v_trans = is_transient_cluster_error(v_exc, db_type=prof_snap["db_type"])
                                if v_broken:
                                    session.mark_broken(str(v_exc))
                                if verify_mode == "auto" and is_inc and (v_broken or v_trans):
                                    # Inceptor INSERT 已提交落库；auto 模式下复核超时记录 WARNING 并估算行数，绝不推翻已提交的当日结果
                                    sampled_est = max(0, estimate_sampled_rows(src_cnt, options))
                                    est_rows = sampled_est if day_insert_rc_unreliable else 0
                                    if day_insert_rc_unreliable:
                                        day_ins += est_rows
                                    tbl_verify_warnings += 1
                                    est_note = (
                                        f"按抽样预估行数 {sampled_est} 估算"
                                        if format_sampling_label(options)
                                        else f"按源日行数 {src_cnt} 估算"
                                    )
                                    audit.append_item(
                                        run_id=run_id,
                                        seq=_next_seq(),
                                        schema_name=sch,
                                        table_name=tbl,
                                        target_date=d_str,
                                        phase="VERIFY",
                                        action_type="VERIFY_COUNT",
                                        status="WARNING",
                                        affected_rows=est_rows,
                                        duration_ms=v_ms,
                                        executed_sql=v_sql,
                                        error_message=f"已写入，但行数复核超时（{est_note}）: {v_exc}",
                                    )
                                    if session.is_broken and d_idx < tgt_parsed.total_days:
                                        session, dialect, applied_session_sets = _reconnect_worker_session(
                                            session, dialect, applied_session_sets
                                        )
                                        worker_local.last_storage_engine = meta.storage_engine
                                else:
                                    audit.append_item(
                                        run_id=run_id,
                                        seq=_next_seq(),
                                        schema_name=sch,
                                        table_name=tbl,
                                        target_date=d_str,
                                        phase="VERIFY",
                                        action_type="VERIFY_COUNT",
                                        status="FAILED",
                                        duration_ms=v_ms,
                                        executed_sql=v_sql,
                                        error_message=str(v_exc),
                                    )
                                    raise

                        if eff_commit_mode == "per_day" and session.in_transaction:
                            session.commit()

                        # 当日完成（per_day 模式下已落库提交）后再计入表级统计，确保回滚日零虚报
                        tbl_del += day_del
                        tbl_ins += day_ins
                        tbl_trunc += day_trunc
                        tbl_add += day_add
                        tbl_split += day_split
                        tbl_days_done += 1
                        tbl_steps_emitted += 1
                        LIVE_PROGRESS_STORE.update(
                            prog_key,
                            done_steps_delta=1,
                            table_idx=idx,
                            table_patch={
                                "current_day": d_str,
                                "stage": "按日复制",
                                "days_done": tbl_days_done,
                                "inserted_rows": tbl_ins,
                                "deleted_rows": tbl_del,
                                "duration_ms": int((time.perf_counter() - tbl_t0) * 1000),
                            },
                        )
                        _emit_progress(
                            "按日复制",
                            f"[{t_idx}/{total_tables}] {fq_display} 完成 {d_str}（+{day_ins} 行）",
                            ops_delta=1,
                        )

                    if table_stopped:
                        was_user_cancel = cancel_flag.is_set()
                        rolled_back_stop = False
                        if session.in_transaction:
                            session.rollback()
                            rolled_back_stop = True
                            audit.append_item(
                                run_id=run_id,
                                seq=_next_seq(),
                                schema_name=sch,
                                table_name=tbl,
                                phase="ROLLBACK",
                                action_type="ROLLBACK_ON_CANCEL" if was_user_cancel else "ROLLBACK_ON_FAIL_FAST",
                                status="ROLLED_BACK",
                                error_message=(
                                    "任务被用户取消，当前表未提交变更已回滚"
                                    if was_user_cancel
                                    else "因其他表失败已中止，当前表未提交变更已回滚"
                                ),
                            )
                        if not session.is_broken:
                            session.reset_idle_transaction()
                        committed_partial = not (rolled_back_stop and eff_commit_mode == "per_table")
                        eff_del = tbl_del if committed_partial else 0
                        eff_ins = tbl_ins if committed_partial else 0
                        eff_trunc = tbl_trunc if committed_partial else 0
                        eff_add = tbl_add if committed_partial else 0
                        eff_split = tbl_split if committed_partial else 0

                        tbl_ms = int((time.perf_counter() - tbl_t0) * 1000)
                        if was_user_cancel:
                            stop_msg = (
                                "任务被取消（当前表已回滚）"
                                if not committed_partial
                                else f"任务被取消（按天提交模式：此前已提交 {tbl_days_done} 天，剩余天数已中止）"
                            )
                            stop_status = "CANCELLED"
                            summary_action = "CANCELLED"
                            summary_status = "ROLLED_BACK" if not committed_partial else "CANCELLED"
                            report_prefix = "⏹️"
                        else:
                            stop_msg = (
                                "因其他表失败已中止（当前表已回滚）"
                                if not committed_partial
                                else f"因其他表失败已中止（按天提交模式：此前已提交 {tbl_days_done} 天，剩余天数已中止）"
                            )
                            stop_status = "SKIPPED"
                            summary_action = "STOPPED_ON_ERROR"
                            summary_status = "ROLLED_BACK" if not committed_partial else "SKIPPED"
                            report_prefix = "⏭️"

                        audit.append_item(
                            run_id=run_id,
                            seq=_next_seq(),
                            schema_name=sch,
                            table_name=tbl,
                            phase="TABLE_SUMMARY",
                            action_type=summary_action,
                            status=summary_status,
                            affected_rows=eff_ins,
                            duration_ms=tbl_ms,
                            error_message=stop_msg,
                        )
                        LIVE_PROGRESS_STORE.update(
                            prog_key,
                            table_idx=idx,
                            table_patch={
                                "status": stop_status,
                                "current_day": "",
                                "stage": "已取消" if was_user_cancel else "已中止",
                                "days_done": 0 if not committed_partial else tbl_days_done,
                                "inserted_rows": eff_ins,
                                "deleted_rows": eff_del,
                                "duration_ms": tbl_ms,
                                "message": stop_msg,
                            },
                        )
                        return _record_outcome(
                            idx,
                            {
                                "outcome": stop_status,
                                "del_rows": eff_del,
                                "ins_rows": eff_ins,
                                "trunc_parts": eff_trunc,
                                "add_parts": eff_add,
                                "split_parts": eff_split,
                                "table_result": {
                                    "fq_name": fq_display,
                                    "status": stop_status,
                                    "storage_engine": meta.storage_engine,
                                    "date_format": meta.detected_date_format.value,
                                    "days_processed": 0 if not committed_partial else tbl_days_done,
                                    "days_skipped": tbl_days_skipped,
                                    "deleted_rows": eff_del,
                                    "inserted_rows": eff_ins,
                                    "truncated_partitions": eff_trunc,
                                    "added_partitions": eff_add,
                                    "split_partitions": eff_split,
                                    "duration_ms": tbl_ms,
                                    "message": stop_msg,
                                },
                                "report_line": f"{report_prefix} {fq_display} | {stop_msg} | 耗时: {_format_duration_sec(tbl_ms)}",
                            },
                        )

                    if eff_commit_mode == "per_table" and session.in_transaction:
                        session.commit()
                    if not session.is_broken:
                        session.reset_idle_transaction()

                    tbl_ms = int((time.perf_counter() - tbl_t0) * 1000)
                    if tbl_days_done == 0 and tbl_days_skipped > 0:
                        t_status = "SKIPPED"
                        msg = f"全部 {tbl_days_skipped} 天均因来源日重叠自动跳过"
                        rep_line = f"⏭️ {fq_display} | {msg} | 耗时: {_format_duration_sec(tbl_ms)}"
                        eff_del_out = 0
                        eff_ins_out = 0
                        eff_trunc_out = 0
                        eff_add_out = 0
                        eff_split_out = 0
                    else:
                        t_status = "SUCCESS"
                        eff_del_out = tbl_del
                        eff_ins_out = tbl_ins
                        eff_trunc_out = tbl_trunc
                        eff_add_out = tbl_add
                        eff_split_out = tbl_split
                        part_parts: List[str] = []
                        if tbl_trunc:
                            part_parts.append(f"截断 {tbl_trunc} 分区")
                        if tbl_add:
                            part_parts.append(f"新建 {tbl_add} 分区")
                        if tbl_split:
                            part_parts.append(f"SPLIT 分裂 {tbl_split} 次")
                        if tbl_del or not part_parts:
                            part_parts.append(f"删除 {tbl_del} 行")
                        clean_msg = " / ".join(part_parts)
                        warn_tag = (
                            f" | ⚠️ {tbl_verify_warnings} 天已写入但行数复核超时（按源日估算）"
                            if tbl_verify_warnings > 0
                            else ""
                        )
                        msg = f"完成 {tbl_days_done} 天（跳过 {tbl_days_skipped} 天）| 清理: {clean_msg} | 插入: {tbl_ins} 行{warn_tag}"
                        rep_line = f"✅ {fq_display} | {msg} | 耗时: {_format_duration_sec(tbl_ms)}"

                    audit.append_item(
                        run_id=run_id,
                        seq=_next_seq(),
                        schema_name=sch,
                        table_name=tbl,
                        phase="TABLE_SUMMARY",
                        action_type="SUMMARY",
                        status=t_status,
                        affected_rows=tbl_ins,
                        duration_ms=tbl_ms,
                        error_message="" if (t_status == "SUCCESS" and tbl_verify_warnings == 0) else msg,
                    )
                    LIVE_PROGRESS_STORE.update(
                        prog_key,
                        table_idx=idx,
                        table_patch={
                            "status": t_status,
                            "current_day": "",
                            "stage": "已完成" if t_status == "SUCCESS" else "已跳过",
                            "days_done": tbl_days_done,
                            "inserted_rows": tbl_ins,
                            "deleted_rows": tbl_del,
                            "duration_ms": tbl_ms,
                            "message": msg,
                        },
                    )
                    _emit_progress(
                        "执行复制",
                        f"[{t_idx}/{total_tables}] {fq_display} 完成",
                        table_done_delta=1,
                    )
                    return _record_outcome(
                        idx,
                        {
                            "outcome": t_status,
                            "del_rows": eff_del_out,
                            "ins_rows": eff_ins_out,
                            "trunc_parts": eff_trunc_out,
                            "add_parts": eff_add_out,
                            "split_parts": eff_split_out,
                            "table_result": {
                                "fq_name": fq_display,
                                "status": t_status,
                                "storage_engine": meta.storage_engine,
                                "date_format": meta.detected_date_format.value,
                                "days_processed": tbl_days_done,
                                "days_skipped": tbl_days_skipped,
                                "deleted_rows": tbl_del,
                                "inserted_rows": tbl_ins,
                                "truncated_partitions": tbl_trunc,
                                "added_partitions": tbl_add,
                                "split_partitions": tbl_split,
                                "verify_warnings": tbl_verify_warnings,
                                "duration_ms": tbl_ms,
                                "message": msg,
                            },
                            "report_line": rep_line,
                        },
                    )

                except Exception as tbl_exc:
                    if is_transport_broken_error(tbl_exc) or session.is_broken:
                        session.mark_broken(str(tbl_exc))
                    meta_engine = meta.storage_engine if meta is not None else "UNKNOWN"
                    meta_fmt = meta.detected_date_format.value if meta is not None else ""
                    if (
                        isinstance(tbl_exc, InterruptedError)
                        or cancel_flag.is_set()
                        or guard.handle.cancel_event.is_set()
                        or guard.handle.reclaimed
                        or _check_user_cancel()
                    ):
                        cancel_flag.set()
                        stop_event.set()
                        rolled_back_cancel = False
                        if session.in_transaction and not session.is_broken:
                            try:
                                session.rollback()
                                rolled_back_cancel = True
                            except Exception:
                                pass
                        if not session.is_broken:
                            session.reset_idle_transaction()
                        if rolled_back_cancel:
                            audit.append_item(
                                run_id=run_id,
                                seq=_next_seq(),
                                schema_name=sch,
                                table_name=tbl,
                                phase="ROLLBACK",
                                action_type="ROLLBACK_ON_CANCEL",
                                status="ROLLED_BACK",
                                error_message="任务被中止，正在执行的 SQL 已中断且当前表未提交变更已回滚",
                            )
                        committed_partial = not (rolled_back_cancel and eff_commit_mode == "per_table")
                        eff_del = tbl_del if committed_partial else 0
                        eff_ins = tbl_ins if committed_partial else 0
                        eff_trunc = tbl_trunc if committed_partial else 0
                        eff_add = tbl_add if committed_partial else 0
                        eff_split = tbl_split if committed_partial else 0
                        tbl_ms = int((time.perf_counter() - tbl_t0) * 1000)
                        stop_msg = (
                            "任务被取消（当前表已回滚）"
                            if not committed_partial
                            else f"任务被取消（按天提交模式：此前已提交 {tbl_days_done} 天，剩余天数已中止）"
                        )
                        audit.append_item(
                            run_id=run_id,
                            seq=_next_seq(),
                            schema_name=sch,
                            table_name=tbl,
                            phase="TABLE_SUMMARY",
                            action_type="CANCELLED",
                            status="ROLLED_BACK" if not committed_partial else "CANCELLED",
                            affected_rows=eff_ins,
                            duration_ms=tbl_ms,
                            error_message=stop_msg,
                        )
                        LIVE_PROGRESS_STORE.update(
                            prog_key,
                            table_idx=idx,
                            table_patch={
                                "status": "CANCELLED",
                                "current_day": "",
                                "stage": "已取消",
                                "days_done": 0 if not committed_partial else tbl_days_done,
                                "inserted_rows": eff_ins,
                                "deleted_rows": eff_del,
                                "duration_ms": tbl_ms,
                                "message": stop_msg,
                            },
                        )
                        return _record_outcome(
                            idx,
                            {
                                "outcome": "CANCELLED",
                                "del_rows": eff_del,
                                "ins_rows": eff_ins,
                                "trunc_parts": eff_trunc,
                                "add_parts": eff_add,
                                "split_parts": eff_split,
                                "table_result": {
                                    "fq_name": fq_display,
                                    "status": "CANCELLED",
                                    "storage_engine": meta_engine,
                                    "date_format": meta_fmt,
                                    "days_processed": 0 if not committed_partial else tbl_days_done,
                                    "days_skipped": tbl_days_skipped,
                                    "deleted_rows": eff_del,
                                    "inserted_rows": eff_ins,
                                    "truncated_partitions": eff_trunc,
                                    "added_partitions": eff_add,
                                    "split_partitions": eff_split,
                                    "duration_ms": tbl_ms,
                                    "message": stop_msg,
                                },
                                "report_line": f"⏹️ {fq_display} | {stop_msg} | 耗时: {_format_duration_sec(tbl_ms)}",
                            },
                        )
                    # 单表失败：回滚当前事务（per_table 模式下整表所有日期原子撤销；per_day 模式仅撤销当日）
                    rolled_back = False
                    if session.in_transaction and not session.is_broken:
                        try:
                            session.rollback()
                            rolled_back = True
                        except Exception:
                            pass
                    if not session.is_broken:
                        session.reset_idle_transaction()
                    if rolled_back:
                        audit.append_item(
                            run_id=run_id,
                            seq=_next_seq(),
                            schema_name=sch,
                            table_name=tbl,
                            phase="ROLLBACK",
                            action_type="ROLLBACK_ON_ERROR",
                            status="ROLLED_BACK",
                            error_message=f"单表失败已触发事务回滚 ({eff_commit_mode}): {tbl_exc}",
                        )
                    rem_steps = max(0, tgt_parsed.total_days - tbl_steps_emitted)
                    tbl_ms = int((time.perf_counter() - tbl_t0) * 1000)

                    full_table_rolled_back = bool(rolled_back and eff_commit_mode == "per_table")
                    eff_del = 0 if full_table_rolled_back else tbl_del
                    eff_ins = 0 if full_table_rolled_back else tbl_ins
                    eff_trunc = 0 if full_table_rolled_back else tbl_trunc
                    eff_add = 0 if full_table_rolled_back else tbl_add
                    eff_split = 0 if full_table_rolled_back else tbl_split

                    audit.append_item(
                        run_id=run_id,
                        seq=_next_seq(),
                        schema_name=sch,
                        table_name=tbl,
                        phase="TABLE_SUMMARY",
                        action_type="FAILED",
                        status="FAILED",
                        affected_rows=eff_ins,
                        duration_ms=tbl_ms,
                        error_message=str(tbl_exc),
                    )
                    if full_table_rolled_back:
                        rb_tag = "（该表全部改动已回滚）"
                    elif tbl_days_done > 0:
                        rb_tag = f"（已提交前 {tbl_days_done} 天，后续失败已中止）"
                    else:
                        rb_tag = ""
                    LIVE_PROGRESS_STORE.update(
                        prog_key,
                        done_steps_delta=rem_steps,
                        table_idx=idx,
                        table_patch={
                            "status": "FAILED",
                            "current_day": "",
                            "stage": "失败回滚" if full_table_rolled_back else "执行失败",
                            "days_done": 0 if full_table_rolled_back else tbl_days_done,
                            "inserted_rows": eff_ins,
                            "deleted_rows": eff_del,
                            "duration_ms": tbl_ms,
                            "message": str(tbl_exc),
                        },
                    )
                    _emit_progress(
                        "执行复制",
                        f"[{t_idx}/{total_tables}] {fq_display} 失败",
                        ops_delta=rem_steps,
                        table_done_delta=1,
                    )
                    outcome = _record_outcome(
                        idx,
                        {
                            "outcome": "FAILED",
                            "del_rows": eff_del,
                            "ins_rows": eff_ins,
                            "trunc_parts": eff_trunc,
                            "add_parts": eff_add,
                            "split_parts": eff_split,
                            "table_result": {
                                "fq_name": fq_display,
                                "status": "FAILED",
                                "storage_engine": meta_engine,
                                "date_format": meta_fmt,
                                "days_processed": 0 if full_table_rolled_back else tbl_days_done,
                                "days_skipped": tbl_days_skipped,
                                "deleted_rows": eff_del,
                                "inserted_rows": eff_ins,
                                "truncated_partitions": eff_trunc,
                                "added_partitions": eff_add,
                                "split_partitions": eff_split,
                                "duration_ms": tbl_ms,
                                "message": str(tbl_exc),
                            },
                            "report_line": (
                                f"❌ {fq_display} | 失败{rb_tag}: {tbl_exc} | 耗时: {_format_duration_sec(tbl_ms)}"
                            ),
                        },
                    )
                    if not continue_on_error:
                        fail_fast_flag.set()
                        stop_event.set()
                    return outcome

            def _on_exec_worker_error(
                idx: int,
                item: Tuple[str, str],
                exc: Exception,
            ) -> Optional[Dict[str, Any]]:
                """兜底接管单表工作线程外层异常（如会话重连失败），防止单表异常误杀其他健康并发工作线程."""
                sch, tbl = item
                fq_display = f"{sch}.{tbl}" if sch else tbl
                if (
                    isinstance(exc, InterruptedError)
                    or cancel_flag.is_set()
                    or guard.handle.cancel_event.is_set()
                    or guard.handle.reclaimed
                    or _check_user_cancel()
                ):
                    cancel_flag.set()
                    stop_event.set()
                    return None
                audit.append_item(
                    run_id=run_id,
                    seq=_next_seq(),
                    schema_name=sch,
                    table_name=tbl,
                    phase="TABLE_SUMMARY",
                    action_type="FAILED",
                    status="FAILED",
                    error_message=str(exc),
                )
                LIVE_PROGRESS_STORE.update(
                    prog_key,
                    done_steps_delta=tgt_parsed.total_days,
                    table_idx=idx,
                    table_patch={
                        "status": "FAILED",
                        "current_day": "",
                        "stage": "执行失败",
                        "message": str(exc),
                    },
                )
                _emit_progress(
                    "执行复制",
                    f"[{idx + 1}/{total_tables}] {fq_display} 失败",
                    ops_delta=tgt_parsed.total_days,
                    table_done_delta=1,
                )
                outcome = _record_outcome(
                    idx,
                    {
                        "outcome": "FAILED",
                        "del_rows": 0,
                        "ins_rows": 0,
                        "trunc_parts": 0,
                        "add_parts": 0,
                        "split_parts": 0,
                        "table_result": {
                            "fq_name": fq_display,
                            "status": "FAILED",
                            "storage_engine": "UNKNOWN",
                            "date_format": "",
                            "days_processed": 0,
                            "days_skipped": 0,
                            "deleted_rows": 0,
                            "inserted_rows": 0,
                            "truncated_partitions": 0,
                            "added_partitions": 0,
                            "split_partitions": 0,
                            "duration_ms": 0,
                            "message": str(exc),
                        },
                        "report_line": f"❌ {fq_display} | 失败: {exc}",
                    },
                )
                if not continue_on_error:
                    fail_fast_flag.set()
                    stop_event.set()
                return outcome

            try:
                if matched:
                    run_parallel_with_sessions(
                        matched,
                        max_workers=eff_workers,
                        session_factory=_open_worker_writable_session,
                        worker_fn=_execute_single_table,
                        stop_event=stop_event,
                        on_worker_error=_on_exec_worker_error,
                        run_handle=guard.handle,
                        worker_local=worker_local,
                    )
            except Exception as run_exc:
                if (
                    cancel_flag.is_set()
                    or guard.handle.cancel_event.is_set()
                    or guard.handle.reclaimed
                    or _check_user_cancel()
                ):
                    cancel_flag.set()
                    stop_event.set()
                else:
                    fatal_err = str(run_exc)

            cancelled = bool(
                cancel_flag.is_set()
                or guard.handle.cancel_event.is_set()
                or guard.handle.reclaimed
            )

            for idx in range(total_tables):
                out = slot_outcomes[idx]
                if out is not None:
                    oc = out["outcome"]
                    if oc == "SUCCESS":
                        succ_tables += 1
                    elif oc == "FAILED":
                        fail_tables += 1
                    elif oc == "SKIPPED":
                        skip_tables += 1
                    total_del_rows += int(out["del_rows"])
                    total_ins_rows += int(out["ins_rows"])
                    total_trunc_parts += int(out["trunc_parts"])
                    total_add_parts += int(out["add_parts"])
                    total_split_parts += int(out["split_parts"])
                    table_results.append(out["table_result"])
                    report_lines.append(out["report_line"])
                else:
                    if cancelled:
                        rem_status = "CANCELLED"
                        rem_stage = "已取消"
                        rem_msg = "任务被取消（未开始）"
                    elif fatal_err and idx in started_indices:
                        rem_status = "FAILED"
                        rem_stage = "执行异常"
                        rem_msg = fatal_err
                    else:
                        rem_status = "SKIPPED"
                        rem_stage = "已跳过"
                        rem_msg = (
                            "因前置表失败已中止（未开始）"
                            if fail_fast_flag.is_set()
                            else "因运行异常中止（未开始）"
                        )
                    LIVE_PROGRESS_STORE.update(
                        prog_key,
                        table_idx=idx,
                        table_patch={
                            "status": rem_status,
                            "current_day": "",
                            "stage": rem_stage,
                            "message": rem_msg,
                        },
                    )

            total_ms = int((time.perf_counter() - t_start) * 1000)
            if cancelled:
                final_status = "CANCELLED"
            elif fatal_err:
                final_status = "FAILED"
            elif fail_tables > 0 and succ_tables > 0:
                final_status = "PARTIAL"
            elif fail_tables > 0:
                final_status = "FAILED"
            else:
                final_status = "SUCCESS"

            if not report_lines:
                if cancelled and matched:
                    report_lines.append("⏹️ 任务在开始处理任何表前已被用户取消。")
                else:
                    report_lines.append("⚠️ 未找到任何匹配的有效物理表，请检查表名或 Schema 权限。")

            rule_desc = ", ".join(selected_tables[:5])
            if len(selected_tables) > 5:
                rule_desc += f" ... 等 {len(selected_tables)} 表"
            if table_patterns:
                rule_desc = f"{rule_desc} | 规则: {table_patterns}" if rule_desc else table_patterns

            conc_desc = f"{eff_workers} 线程" + (f"（请求 {req_conc} 线程，{conc_note}）" if conc_note else "")
            sampling_info = build_sampling_summary(options)
            sampling_label = str(sampling_info.get("label") or "")
            sampling_seg = f" | 抽样规则: {sampling_label}" if sampling_label else ""

            report_text = "\n".join(
                [
                    f"【便利工具箱 · 批量日期复制报告 ({dialect_display})】",
                    "====================================",
                    f"审计批次: {run_id}" + (f" (重试自 {parent_run_id})" if parent_run_id else ""),
                    f"目标数据源: {prof_snap['connection_name']} [{prof_snap['db_type']}]",
                    f"目标表规则: {rule_desc}",
                    f"日期字段: {date_column} | 提交粒度: {eff_commit_mode} | 并发线程: {conc_desc}{sampling_seg}",
                    f"基准来源日: {src_date.isoformat()}",
                    f"目标日期: {tgt_parsed.display_range()} (共 {tgt_parsed.total_days} 天)",
                    f"执行状态: {final_status} | 命中 {len(matched)} 表 | 成功 {succ_tables} 表 | 失败 {fail_tables} 表 | 跳过 {skip_tables} 表",
                    f"变更聚合: 插入 {total_ins_rows} 行 | 删除 {total_del_rows} 行 | 截断 {total_trunc_parts} / 新建 {total_add_parts} / SPLIT {total_split_parts} 分区",
                    f"总计耗时: {_format_duration_sec(total_ms)}",
                    "------------------------------------",
                    "[处理明细]",
                    *report_lines,
                    "====================================",
                ]
            )

            run_record = audit.finalize_run(
                run_id,
                status=final_status,
                matched_tables=len(matched),
                succeeded_tables=succ_tables,
                failed_tables=fail_tables,
                skipped_tables=skip_tables,
                total_deleted_rows=total_del_rows,
                total_inserted_rows=total_ins_rows,
                total_truncated_partitions=total_trunc_parts,
                total_added_partitions=total_add_parts,
                total_split_partitions=total_split_parts,
                duration_ms=total_ms,
                report_text=report_text,
                error_message=fatal_err,
            )
            guard.mark_finalized()

            if not guard.handle.reclaimed:
                LIVE_PROGRESS_STORE.update(
                    prog_key,
                    percent=100,
                    done_steps=max(1, len(matched) * max(1, tgt_parsed.total_days)),
                    status=final_status,
                    active_stage="执行完成" if final_status == "SUCCESS" else f"结束 ({final_status})",
                )

            if progress_cb:
                progress_cb(
                    100,
                    "执行完成" if final_status == "SUCCESS" else f"结束 ({final_status})",
                    f"成功 {succ_tables} / 失败 {fail_tables} / 跳过 {skip_tables} 表，插入 {total_ins_rows} 行",
                    len(matched),
                    len(matched),
                )

            failed_tables_list = [r["fq_name"] for r in table_results if r["status"] == "FAILED"]
            warning_msg = ""
            if len(matched) == 0:
                warning_msg = "未找到任何匹配的有效物理表，请检查表名或 Schema 权限"
            elif final_status == "PARTIAL":
                warning_msg = f"部分表失败（成功 {succ_tables} / 失败 {fail_tables}），可一键重试失败表"
            elif final_status == "CANCELLED":
                warning_msg = "任务已被用户取消"

            return {
                "ok": not bool(fatal_err),
                "run_id": run_id,
                "parent_run_id": parent_run_id,
                "status": str(run_record.get("status") or final_status),
                "error": fatal_err,
                "warning": warning_msg,
                "message": f"批次 {run_id} 完成：成功 {succ_tables} / 失败 {fail_tables} / 跳过 {skip_tables} 表",
                "audit_digest": run_record.get("audit_digest", ""),
                "effective_commit_mode": eff_commit_mode,
                "summary": {
                    "matched_tables": len(matched),
                    "succeeded_tables": succ_tables,
                    "failed_tables": fail_tables,
                    "skipped_tables": skip_tables,
                    "total_deleted_rows": total_del_rows,
                    "total_inserted_rows": total_ins_rows,
                    "total_truncated_partitions": total_trunc_parts,
                    "total_added_partitions": total_add_parts,
                    "total_split_partitions": total_split_parts,
                    "duration_ms": total_ms,
                    "requested_concurrency": req_conc,
                    "effective_concurrency": eff_workers,
                    "concurrency_note": conc_note,
                    "sampling": sampling_info,
                },
                "failed_tables": failed_tables_list,
                "tables": table_results,
                "report_text": report_text,
            }
