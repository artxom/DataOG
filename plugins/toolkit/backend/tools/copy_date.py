"""Tool #1: 批量日期数据复制引擎 (rdam.copy_date 系统化改造) (tools/copy_date.py)."""

from __future__ import annotations

import datetime
import re
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..audit import AuditService
from ..db_session import (
    TABLE_LOCK_REGISTRY,
    ManagedDbSession,
    get_connection_profile_snapshot,
    open_readonly_session,
    open_writable_session,
)
from ..dialects import (
    DialectAdapter,
    ParsedTargetDates,
    TableInspectMeta,
    create_dialect_adapter,
    parse_single_date,
    parse_target_dates,
)
from ..dialects.base import DayStepAction, clean_column_name_input, compile_table_rule, pattern_matches
from .base import BaseTool, ToolCategory, ToolDescriptor

_VALID_DATE_FORMATS = frozenset(
    {"auto", "YYYYMMDD", "YYYY-MM-DD", "YYYY/MM/DD", "INT_YYYYMMDD", "DATE", "TIMESTAMP_RANGE"}
)
_VALID_SPLIT_MODES = frozenset({"auto_maxvalue_and_gap", "maxvalue_only", "always_split", "disabled"})
_VALID_INCEPTOR_MODES = frozenset({"auto", "insert_overwrite", "acid_dml"})
_VALID_COMMIT_MODES = frozenset({"auto", "per_table", "per_day"})
_VALID_VERIFY_MODES = frozenset({"auto", "always", "never"})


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
    ) -> None:
        if not key:
            return
        total_days = max(1, len(days))
        total_steps = max(1, len(tables) * total_days)
        now = time.monotonic()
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
            if percent is not None:
                rec["percent"] = max(0, min(100, int(percent)))
            if done_steps is not None:
                rec["done_steps"] = max(0, int(done_steps))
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
            snap["tables"] = [dict(t) for t in rec["tables"]]
            return snap


LIVE_PROGRESS_STORE = _LiveProgressStore()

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
    "verify_rowcount": "auto",  # auto | always | never
    "escape_underscore_in_patterns": True,
    "max_days": 90,
    "timeout_sec": 120,
    "continue_on_error": True,
}


def _merge_options(raw_opts: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    merged = dict(DEFAULT_OPTIONS)
    if isinstance(raw_opts, dict):
        for k, v in raw_opts.items():
            if v is not None:
                merged[k] = v
    merged["max_days"] = max(1, min(3660, int(merged.get("max_days") or 90)))
    merged["timeout_sec"] = max(10, min(3600, int(merged.get("timeout_sec") or 120)))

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
            version="1.2.4",
            summary=(
                "脱胎于 rdam.copy_date 存储过程，支持多表精确勾选/通配批量按日复制、区间/离散多日补数、"
                "DWS ORA 兼容模式与 MAXVALUE/空洞 SPLIT 分区、星环 Inceptor ORC ACID 与 ArgoDB Holodesk 表、单表原子回滚与不可变审计账本。"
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
        if not meta.blockers and meta.date_column is not None:
            try:
                src_rows = dialect.count_rows_for_date(session, meta, src_date)
            except Exception as exc:
                meta.warnings.append(f"基准日行数统计失败: {exc}")

        effective_days = [
            d for d in tgt_parsed.dates if not (d == src_date and bool(options.get("skip_source_date", True)))
        ]
        strategy = dialect.describe_table_strategy(meta, effective_days or tgt_parsed.dates, options)

        warnings = list(meta.warnings)
        blockers = list(meta.blockers)

        if blockers:
            status = "BLOCKED"
        elif not effective_days:
            status = "SKIP"
            warnings.append("全部目标日期均与基准来源日重叠且已开启跳过来源日，无需变更")
        elif src_rows == 0 and bool(options.get("skip_empty_source", True)):
            status = "SKIP"
            warnings.append(f"基准日 {src_date.isoformat()} 源数据为 0 行，已开启「空源自动跳过」保护")
        else:
            if src_rows == 0:
                warnings.append(f"基准日 {src_date.isoformat()} 源数据为 0 行，但已关闭空源保护，将清空目标区间")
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

        with open_readonly_session(ctx, conn_id, timeout_sec=min(60, options["timeout_sec"])) as session:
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

            total = len(matched)
            if progress_cb:
                progress_cb(25, "元数据巡检", f"命中 {total} 张物理表，开始探测字段格式与分区边界...", 0, max(1, total))

            table_entries: List[Dict[str, Any]] = []
            for idx, (sch, tbl) in enumerate(matched, start=1):
                if cancel_check and cancel_check():
                    raise RuntimeError("预检任务已被用户取消")
                if progress_cb:
                    pct = 25 + int(70 * idx / max(1, total))
                    progress_cb(pct, "逐表预检", f"[{idx}/{total}] 巡检 {sch}.{tbl}", idx - 1, total)
                meta = dialect.inspect_table(session, sch, tbl, date_column, src_date, options)
                entry = self._build_table_plan_entry(dialect, session, meta, src_date, tgt_parsed, options)
                table_entries.append(entry)

            caps = dialect.capabilities.to_dict()
            sql_compat = dialect.sql_compatibility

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
            dialect.capabilities.default_commit_mode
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
        with open_readonly_session(ctx, conn_id, timeout_sec=min(60, options["timeout_sec"])) as ro_sess:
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

        fq_list = [f"{s}.{t}" if s else t for (s, t) in matched]

        # 先准备 run_id，获取表级写互斥锁后再创建 RUNNING 主单（冲突时直接拦截）
        run_id = f"RUN-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        acquired_locks = TABLE_LOCK_REGISTRY.acquire_many(conn_id, fq_list, run_id)

        try:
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
                plan_snapshot={"matched_tables": fq_list, "dialect": caps_snapshot},
                task_id=task_id,
                parent_run_id=parent_run_id,
            )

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
            eff_commit_mode = "per_table"
            dialect_display = caps_snapshot.get("display_name") or prof_snap["db_type"]
            prog_key = task_id or run_id
            day_strs = [d.isoformat() for d in tgt_parsed.dates]
            LIVE_PROGRESS_STORE.init_run(
                prog_key,
                run_id=run_id,
                connection_name=prof_snap["connection_name"],
                days=day_strs,
                tables=fq_list,
            )

            def _next_seq() -> int:
                nonlocal seq
                seq += 1
                return seq

            try:
                with open_writable_session(
                    ctx, conn_id, timeout_sec=options["timeout_sec"], supports_savepoint=supports_sp
                ) as session:
                    dialect = create_dialect_adapter(
                        prof_snap["db_type"], default_schema=prof_snap["default_schema"], session=session
                    )
                    dialect_display = dialect.capabilities.display_name
                    raw_cm = str(options.get("commit_mode") or "auto").lower()
                    if raw_cm == "auto":
                        eff_commit_mode = dialect.capabilities.default_commit_mode
                    elif raw_cm == "per_table" and not dialect.capabilities.supports_dml_rollback:
                        eff_commit_mode = "per_day"
                    else:
                        eff_commit_mode = raw_cm

                    verify_mode = str(options.get("verify_rowcount") or "auto").lower()
                    total_tables = len(matched)
                    total_ops = max(1, total_tables * max(1, tgt_parsed.total_days))
                    done_ops = 0
                    applied_session_sets: set[str] = set()

                    for t_idx, (sch, tbl) in enumerate(matched, start=1):
                        if cancel_check and cancel_check():
                            cancelled = True
                            break

                        fq_display = f"{sch}.{tbl}" if sch else tbl
                        tbl_t0 = time.perf_counter()
                        tbl_del = 0
                        tbl_ins = 0
                        tbl_trunc = 0
                        tbl_add = 0
                        tbl_split = 0
                        tbl_days_done = 0
                        tbl_days_skipped = 0

                        pct_tbl = 10 + int(85 * done_ops / total_ops)
                        LIVE_PROGRESS_STORE.update(
                            prog_key,
                            percent=pct_tbl,
                            done_steps=done_ops,
                            active_table_idx=t_idx - 1,
                            active_table=fq_display,
                            active_day=day_strs[0] if day_strs else "",
                            active_day_idx=0,
                            active_stage="探测元数据与分区",
                            table_idx=t_idx - 1,
                            table_patch={"status": "RUNNING"},
                        )
                        if progress_cb:
                            progress_cb(
                                pct_tbl,
                                "执行复制",
                                f"[{t_idx}/{total_tables}] 准备处理 {fq_display}...",
                                t_idx - 1,
                                total_tables,
                            )

                        # 每次开始前重新探测该表实时元数据与分区边界
                        meta = dialect.inspect_table(session, sch, tbl, date_column, src_date, options)
                        if meta.blockers:
                            reason = "; ".join(meta.blockers)
                            fail_tables += 1
                            done_ops += tgt_parsed.total_days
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
                                duration_ms=int((time.perf_counter() - tbl_t0) * 1000),
                                error_message=reason,
                            )
                            table_results.append(
                                {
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
                                    "duration_ms": int((time.perf_counter() - tbl_t0) * 1000),
                                    "message": f"阻断失败: {reason}",
                                }
                            )
                            report_lines.append(f"❌ {fq_display} | 阻断失败: {reason}")
                            LIVE_PROGRESS_STORE.update(
                                prog_key,
                                percent=10 + int(85 * done_ops / total_ops),
                                done_steps=done_ops,
                                table_idx=t_idx - 1,
                                table_patch={
                                    "status": "FAILED",
                                    "duration_ms": int((time.perf_counter() - tbl_t0) * 1000),
                                    "message": reason,
                                },
                            )
                            session.reset_idle_transaction()
                            if not bool(options.get("continue_on_error", True)):
                                break
                            continue

                        # 空源日保护
                        src_cnt = dialect.count_rows_for_date(session, meta, src_date)
                        session.reset_idle_transaction()
                        if src_cnt == 0 and bool(options.get("skip_empty_source", True)):
                            reason = f"基准来源日 {src_date.isoformat()} 为 0 行（已启用空源跳过保护）"
                            skip_tables += 1
                            done_ops += tgt_parsed.total_days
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
                                duration_ms=int((time.perf_counter() - tbl_t0) * 1000),
                                error_message=reason,
                            )
                            table_results.append(
                                {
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
                                    "duration_ms": int((time.perf_counter() - tbl_t0) * 1000),
                                    "message": reason,
                                }
                            )
                            report_lines.append(f"⏭️ {fq_display} | 跳过: {reason}")
                            LIVE_PROGRESS_STORE.update(
                                prog_key,
                                percent=10 + int(85 * done_ops / total_ops),
                                done_steps=done_ops,
                                table_idx=t_idx - 1,
                                table_patch={
                                    "status": "SKIPPED",
                                    "duration_ms": int((time.perf_counter() - tbl_t0) * 1000),
                                    "message": reason,
                                },
                            )
                            continue

                        live_part_info = meta.partition_info.clone()
                        table_cancelled = False

                        try:
                            if eff_commit_mode == "per_table" and dialect.capabilities.supports_dml_rollback:
                                session.begin()

                            for d_idx, tgt_d in enumerate(tgt_parsed.dates, start=1):
                                if cancel_check and cancel_check():
                                    table_cancelled = True
                                    cancelled = True
                                    break

                                d_str = tgt_d.isoformat()
                                pct_day = 10 + int(85 * done_ops / total_ops)
                                LIVE_PROGRESS_STORE.update(
                                    prog_key,
                                    percent=pct_day,
                                    done_steps=done_ops,
                                    active_table_idx=t_idx - 1,
                                    active_table=fq_display,
                                    active_day=d_str,
                                    active_day_idx=d_idx - 1,
                                    active_stage="按日复制",
                                    table_idx=t_idx - 1,
                                    table_patch={"status": "RUNNING", "days_done": tbl_days_done, "inserted_rows": tbl_ins},
                                )
                                if progress_cb:
                                    progress_cb(
                                        pct_day,
                                        "按日复制",
                                        f"[{t_idx}/{total_tables}] {fq_display} ({d_idx}/{tgt_parsed.total_days}: {d_str})",
                                        t_idx - 1,
                                        total_tables,
                                    )

                                if tgt_d == src_date and bool(options.get("skip_source_date", True)):
                                    tbl_days_skipped += 1
                                    done_ops += 1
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
                                    continue

                                if eff_commit_mode == "per_day" and dialect.capabilities.supports_dml_rollback:
                                    session.begin()

                                steps = dialect.build_day_steps(meta, live_part_info, src_date, tgt_d, options)
                                day_insert_rc_unreliable = False
                                day_del = 0
                                day_ins = 0
                                day_trunc = 0
                                day_add = 0
                                day_split = 0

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
                                    for recover_round in range(3):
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
                                            recovery = None
                                            if recover_round < 2 and not session.in_transaction:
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
                                                        p_rc = prep_res.rowcount if prep_res.rowcount >= 0 else 0
                                                        if prep_act == "DELETE":
                                                            day_del += p_rc
                                                        elif prep_act == "TRUNCATE_PARTITION":
                                                            day_trunc += 1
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
                                                    if executed_any_prep or retry_sql.strip() != executed_sql.strip():
                                                        cur_step = DayStepAction(
                                                            phase=cur_step.phase,
                                                            action_type=next_act,
                                                            sql=retry_sql,
                                                            description=cur_step.description,
                                                        )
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

                                # JDBC / Inceptor rowcount 不可靠或开启强制核验时，按目标日核验实际写入行数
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

                                if eff_commit_mode == "per_day" and session.in_transaction:
                                    session.commit()

                                # 当日完成（per_day 模式下已落库提交）后再计入表级统计，确保回滚日零虚报
                                tbl_del += day_del
                                tbl_ins += day_ins
                                tbl_trunc += day_trunc
                                tbl_add += day_add
                                tbl_split += day_split
                                tbl_days_done += 1
                                done_ops += 1
                                LIVE_PROGRESS_STORE.update(
                                    prog_key,
                                    percent=10 + int(85 * done_ops / total_ops),
                                    done_steps=done_ops,
                                    table_idx=t_idx - 1,
                                    table_patch={
                                        "days_done": tbl_days_done,
                                        "inserted_rows": tbl_ins,
                                        "deleted_rows": tbl_del,
                                        "duration_ms": int((time.perf_counter() - tbl_t0) * 1000),
                                    },
                                )

                            if table_cancelled:
                                rolled_back_cancel = False
                                if session.in_transaction:
                                    session.rollback()
                                    rolled_back_cancel = True
                                    audit.append_item(
                                        run_id=run_id,
                                        seq=_next_seq(),
                                        schema_name=sch,
                                        table_name=tbl,
                                        phase="ROLLBACK",
                                        action_type="ROLLBACK_ON_CANCEL",
                                        status="ROLLED_BACK",
                                        error_message="任务被用户取消，当前表未提交变更已回滚",
                                    )
                                # per_day 或非事务引擎模式下，此前已完成的天数已真实落库，必须如实纳入审计总计
                                committed_partial = not (rolled_back_cancel and eff_commit_mode == "per_table")
                                eff_del = tbl_del if committed_partial else 0
                                eff_ins = tbl_ins if committed_partial else 0
                                eff_trunc = tbl_trunc if committed_partial else 0
                                eff_add = tbl_add if committed_partial else 0
                                eff_split = tbl_split if committed_partial else 0
                                if committed_partial:
                                    total_del_rows += eff_del
                                    total_ins_rows += eff_ins
                                    total_trunc_parts += eff_trunc
                                    total_add_parts += eff_add
                                    total_split_parts += eff_split

                                tbl_ms = int((time.perf_counter() - tbl_t0) * 1000)
                                cancel_msg = (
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
                                    error_message=cancel_msg,
                                )
                                table_results.append(
                                    {
                                        "fq_name": fq_display,
                                        "status": "CANCELLED",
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
                                        "message": cancel_msg,
                                    }
                                )
                                report_lines.append(
                                    f"⏹️ {fq_display} | {cancel_msg} | 耗时: {_format_duration_sec(tbl_ms)}"
                                )
                                LIVE_PROGRESS_STORE.update(
                                    prog_key,
                                    table_idx=t_idx - 1,
                                    table_patch={
                                        "status": "CANCELLED",
                                        "days_done": 0 if not committed_partial else tbl_days_done,
                                        "inserted_rows": eff_ins,
                                        "duration_ms": tbl_ms,
                                        "message": cancel_msg,
                                    },
                                )
                                break

                            if eff_commit_mode == "per_table" and session.in_transaction:
                                session.commit()

                            tbl_ms = int((time.perf_counter() - tbl_t0) * 1000)
                            if tbl_days_done == 0 and tbl_days_skipped > 0:
                                skip_tables += 1
                                t_status = "SKIPPED"
                                msg = f"全部 {tbl_days_skipped} 天均因来源日重叠自动跳过"
                                report_lines.append(f"⏭️ {fq_display} | {msg} | 耗时: {_format_duration_sec(tbl_ms)}")
                            else:
                                succ_tables += 1
                                t_status = "SUCCESS"
                                total_del_rows += tbl_del
                                total_ins_rows += tbl_ins
                                total_trunc_parts += tbl_trunc
                                total_add_parts += tbl_add
                                total_split_parts += tbl_split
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
                                msg = f"完成 {tbl_days_done} 天（跳过 {tbl_days_skipped} 天）| 清理: {clean_msg} | 插入: {tbl_ins} 行"
                                report_lines.append(
                                    f"✅ {fq_display} | {msg} | 耗时: {_format_duration_sec(tbl_ms)}"
                                )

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
                                error_message="" if t_status == "SUCCESS" else msg,
                            )
                            table_results.append(
                                {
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
                                    "duration_ms": tbl_ms,
                                    "message": msg,
                                }
                            )
                            LIVE_PROGRESS_STORE.update(
                                prog_key,
                                percent=10 + int(85 * done_ops / total_ops),
                                done_steps=done_ops,
                                table_idx=t_idx - 1,
                                table_patch={
                                    "status": t_status,
                                    "days_done": tbl_days_done,
                                    "inserted_rows": tbl_ins,
                                    "deleted_rows": tbl_del,
                                    "duration_ms": tbl_ms,
                                    "message": msg,
                                },
                            )

                        except Exception as tbl_exc:
                            # 单表失败：回滚当前事务（per_table 模式下整表所有日期原子撤销；per_day 模式仅撤销当日）
                            rolled_back = False
                            if session.in_transaction:
                                try:
                                    session.rollback()
                                    rolled_back = True
                                except Exception:
                                    pass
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
                            fail_tables += 1
                            done_ops = t_idx * max(1, tgt_parsed.total_days)
                            tbl_ms = int((time.perf_counter() - tbl_t0) * 1000)

                            full_table_rolled_back = bool(rolled_back and eff_commit_mode == "per_table")
                            eff_del = 0 if full_table_rolled_back else tbl_del
                            eff_ins = 0 if full_table_rolled_back else tbl_ins
                            eff_trunc = 0 if full_table_rolled_back else tbl_trunc
                            eff_add = 0 if full_table_rolled_back else tbl_add
                            eff_split = 0 if full_table_rolled_back else tbl_split
                            if not full_table_rolled_back:
                                total_del_rows += eff_del
                                total_ins_rows += eff_ins
                                total_trunc_parts += eff_trunc
                                total_add_parts += eff_add
                                total_split_parts += eff_split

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
                            table_results.append(
                                {
                                    "fq_name": fq_display,
                                    "status": "FAILED",
                                    "storage_engine": meta.storage_engine,
                                    "date_format": meta.detected_date_format.value,
                                    "days_processed": 0 if full_table_rolled_back else tbl_days_done,
                                    "days_skipped": tbl_days_skipped,
                                    "deleted_rows": eff_del,
                                    "inserted_rows": eff_ins,
                                    "truncated_partitions": eff_trunc,
                                    "added_partitions": eff_add,
                                    "split_partitions": eff_split,
                                    "duration_ms": tbl_ms,
                                    "message": str(tbl_exc),
                                }
                            )
                            if full_table_rolled_back:
                                rb_tag = "（该表全部改动已回滚）"
                            elif tbl_days_done > 0:
                                rb_tag = f"（已提交前 {tbl_days_done} 天，后续失败已中止）"
                            else:
                                rb_tag = ""
                            report_lines.append(
                                f"❌ {fq_display} | 失败{rb_tag}: {tbl_exc} | 耗时: {_format_duration_sec(tbl_ms)}"
                            )
                            LIVE_PROGRESS_STORE.update(
                                prog_key,
                                percent=10 + int(85 * done_ops / total_ops),
                                done_steps=done_ops,
                                table_idx=t_idx - 1,
                                table_patch={
                                    "status": "FAILED",
                                    "days_done": 0 if full_table_rolled_back else tbl_days_done,
                                    "inserted_rows": eff_ins,
                                    "duration_ms": tbl_ms,
                                    "message": str(tbl_exc),
                                },
                            )
                            if not bool(options.get("continue_on_error", True)):
                                break

            except Exception as run_exc:
                fatal_err = str(run_exc)

            total_ms = int((time.perf_counter() - t_start) * 1000)
            if fatal_err:
                final_status = "FAILED"
            elif cancelled:
                final_status = "CANCELLED"
            elif fail_tables > 0 and succ_tables > 0:
                final_status = "PARTIAL"
            elif fail_tables > 0:
                final_status = "FAILED"
            else:
                final_status = "SUCCESS"

            if not report_lines:
                report_lines.append("⚠️ 未找到任何匹配的有效物理表，请检查表名或 Schema 权限。")

            rule_desc = ", ".join(selected_tables[:5])
            if len(selected_tables) > 5:
                rule_desc += f" ... 等 {len(selected_tables)} 表"
            if table_patterns:
                rule_desc = f"{rule_desc} | 规则: {table_patterns}" if rule_desc else table_patterns

            report_text = "\n".join(
                [
                    f"【便利工具箱 · 批量日期复制报告 ({dialect_display})】",
                    "====================================",
                    f"审计批次: {run_id}" + (f" (重试自 {parent_run_id})" if parent_run_id else ""),
                    f"目标数据源: {prof_snap['connection_name']} [{prof_snap['db_type']}]",
                    f"目标表规则: {rule_desc}",
                    f"日期字段: {date_column} | 提交粒度: {eff_commit_mode}",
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
                "status": final_status,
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
                },
                "failed_tables": failed_tables_list,
                "tables": table_results,
                "report_text": report_text,
            }
        finally:
            TABLE_LOCK_REGISTRY.release_many(acquired_locks, run_id)
