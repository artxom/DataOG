"""可插拔数据库读写协议适配器抽象 (SPI)、双级取消令牌与读写解耦有界流式管道 (engines/base.py)."""

from __future__ import annotations

import concurrent.futures
import os
import pickle
import queue
import shutil
import tempfile
import threading
import time
import uuid
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from ..db_session import (
    cancel_raw_connection,
    open_readonly_conn,
    open_writable_conn,
    probe_replication_lag_ms,
    snapshot_pg_cancel_handle,
)
from ..diagnostics import extract_exception_diagnostics
from ..type_mapper import build_create_table_ddl, normalize_dialect, qualify_table, quote_ident


def _tag_exc(exc: BaseException, *, stage: str = "", sql: str = "") -> BaseException:
    """无侵入在异常实例上附加失败阶段与触发 SQL，便于外层构建精确诊断明细."""
    try:
        if stage and not getattr(exc, "_dm_stage", ""):
            setattr(exc, "_dm_stage", stage)
        if sql and not getattr(exc, "_dm_failed_sql", ""):
            setattr(exc, "_dm_failed_sql", sql)
    except Exception:
        pass
    return exc


class JobAbortedError(RuntimeError):
    """强行中止信号触发时中断分片执行."""


class _PythonSpillArena:
    """内置通道按需惰性创建的本地临时硬盘中转仓（结束或异常时自动整目录物理清理，严禁向外暴露物理路径）."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._created = False
        self._dir = os.path.join(
            tempfile.gettempdir(),
            "dataog_dm_spill",
            f"py_{os.getpid()}_{uuid.uuid4().hex[:12]}",
        )

    def _ensure_dir(self) -> None:
        if self._created:
            return
        with self._lock:
            if self._created:
                return
            parent = os.path.dirname(self._dir)
            if os.path.isdir(parent):
                now_ts = time.time()
                try:
                    for name in os.listdir(parent):
                        cand = os.path.join(parent, name)
                        if os.path.isdir(cand):
                            try:
                                if (now_ts - os.path.getmtime(cand)) > 43200:
                                    shutil.rmtree(cand, ignore_errors=True)
                            except OSError:
                                pass
                except OSError:
                    pass
            os.makedirs(self._dir, mode=0o700, exist_ok=True)
            try:
                os.chmod(self._dir, 0o700)
            except Exception:
                pass
            self._created = True

    def spill_batch(self, rows: List[List[Any]]) -> str:
        self._ensure_dir()
        with self._lock:
            self._seq += 1
            seq = self._seq
        path = os.path.join(self._dir, f"b_{seq:08x}.pkl")
        payload = pickle.dumps(rows, protocol=pickle.HIGHEST_PROTOCOL)
        try:
            with open(path, "wb") as fp:
                fp.write(payload)
        except OSError as exc:
            reason = getattr(exc, "strerror", "") or exc.__class__.__name__
            raise RuntimeError(f"写入本机硬盘临时中转缓存块失败 ({reason})，请检查磁盘剩余空间") from None
        return path

    @staticmethod
    def load_and_unlink(path: str) -> List[List[Any]]:
        try:
            with open(path, "rb") as fp:
                data = pickle.load(fp)
        except OSError as exc:
            reason = getattr(exc, "strerror", "") or exc.__class__.__name__
            raise RuntimeError(f"读取本机硬盘临时中转缓存块失败 ({reason})") from None
        finally:
            try:
                os.unlink(path)
            except OSError:
                pass
        return data

    @staticmethod
    def safe_unlink(path: str) -> None:
        if path:
            try:
                os.unlink(path)
            except OSError:
                pass

    def cleanup(self) -> None:
        if self._created:
            shutil.rmtree(self._dir, ignore_errors=True)


class CancelToken:
    """双级停止协调器：区分「安全暂停（在途分片自然提交）」与「秒级强停（取消服务端查询并回滚）」."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pause_event = threading.Event()
        self._abort_event = threading.Event()
        self._active_handles: Dict[int, Tuple[Any, str, Any, Any]] = {}

    @staticmethod
    def _dispatch_cancel(raw_conn: Any, db_type: str, stmt: Any, pg_cancel: Any) -> None:
        def _run() -> None:
            try:
                cancel_raw_connection(raw_conn, db_type, stmt, pg_cancel=pg_cancel)
            finally:
                if pg_cancel is not None:
                    pg_cancel.release()

        threading.Thread(target=_run, daemon=True).start()

    def register_handle(self, raw_conn: Any, db_type: str, stmt: Any = None) -> int:
        key = id(raw_conn)
        pg_cancel = snapshot_pg_cancel_handle(raw_conn, db_type)
        already_aborted = False
        with self._lock:
            if self._abort_event.is_set():
                already_aborted = True
            else:
                self._active_handles[key] = (raw_conn, db_type, stmt, pg_cancel)
        if already_aborted:
            self._dispatch_cancel(raw_conn, db_type, stmt, pg_cancel)
        return key

    def unregister_handle(self, key: int) -> None:
        with self._lock:
            entry = self._active_handles.pop(key, None)
        if entry is not None and entry[3] is not None:
            entry[3].release()

    def request_graceful_pause(self) -> None:
        self._pause_event.set()

    def request_force_abort(self) -> None:
        self._pause_event.set()
        with self._lock:
            self._abort_event.set()
            handles = list(self._active_handles.values())
            self._active_handles.clear()
        for raw_conn, db_type, stmt, pg_cancel in handles:
            self._dispatch_cancel(raw_conn, db_type, stmt, pg_cancel)

    @property
    def pause_requested(self) -> bool:
        return self._pause_event.is_set()

    @property
    def abort_requested(self) -> bool:
        return self._abort_event.is_set()


def estimate_batch_bytes(rows: Sequence[Sequence[Any]]) -> int:
    total = 0
    for r in rows:
        for cell in r:
            if cell is None:
                total += 4
            elif isinstance(cell, (bytes, bytearray, memoryview)):
                total += len(cell)
            else:
                total += len(str(cell)) + 2
    return max(64, total)


def resolve_target_key_cols(key_cols: Sequence[str], target_cols: Sequence[str]) -> List[str]:
    """按忽略大小写匹配合并主键至目标列精确大小写，兼容异构大小写差异（Oracle/PG/DWS/MySQL）."""
    tgt_lookup = {str(c).strip().lower(): str(c) for c in target_cols if str(c).strip()}
    resolved: List[str] = []
    seen = set()
    for k in key_cols or []:
        kl = str(k or "").strip().lower()
        if kl and kl in tgt_lookup and kl not in seen:
            seen.add(kl)
            resolved.append(tgt_lookup[kl])
    return resolved


def build_select_expressions(
    column_mappings: Sequence[Dict[str, Any]],
    derived_columns: Sequence[Dict[str, Any]],
    src_db_type: str,
    render_var_fn: Callable[[str], str],
) -> Tuple[List[str], List[str]]:
    """构造源端 SELECT 表达式（支持单列显式 SQL 转换表达式与派生列下推源库）与目标列名清单."""
    dt = normalize_dialect(src_db_type)
    select_exprs: List[str] = []
    target_cols: List[str] = []

    for col in column_mappings:
        if not col.get("keep", True):
            continue
        sc = str(col.get("source_column") or col.get("column_name") or "").strip()
        tc = str(col.get("target_column") or sc).strip()
        if not sc or not tc:
            continue
        raw_expr = str(col.get("source_expr") or "").strip()
        if raw_expr:
            if any(tok in raw_expr for tok in (";", "--", "/*", "*/", "\x00")):
                raise ValueError(f"字段 [{sc}] 的源端转换表达式含非法 SQL 注释或语句分隔符，已拦截")
            rendered = render_var_fn(raw_expr)
            select_exprs.append(f"({rendered}) AS {quote_ident(tc, dt)}")
        else:
            select_exprs.append(quote_ident(sc, dt))
        target_cols.append(tc)

    for dcol in derived_columns or []:
        if not dcol.get("keep", True):
            continue
        raw_dexpr = str(dcol.get("expr") or "").strip()
        tc = str(dcol.get("target_column") or "").strip()
        if raw_dexpr and tc:
            if any(tok in raw_dexpr for tok in (";", "--", "/*", "*/", "\x00")):
                raise ValueError(f"派生列 [{tc}] 表达式含非法 SQL 注释或语句分隔符，已拦截")
            expr = render_var_fn(raw_dexpr)
            select_exprs.append(f"({expr}) AS {quote_ident(tc, dt)}")
            target_cols.append(tc)

    if not select_exprs:
        raise ValueError("至少需要保留 1 个同步字段")
    return select_exprs, target_cols


class BaseProtocolAdapter:
    """所有数据库读写协议适配器的统一基类."""

    dialect_name: str = "GENERIC"
    max_writer_concurrency: int = 16
    supports_native_copy_pipe: bool = False

    def build_select_sql(
        self,
        schema_name: str,
        table_name: str,
        select_exprs: Sequence[str],
        predicate_sql: str = "",
        partition_name: str = "",
        table_sample_sql: str = "",
    ) -> str:
        _ = (partition_name, table_sample_sql)
        fq = qualify_table(schema_name, table_name, self.dialect_name)
        cols_sql = ", ".join(select_exprs)
        where = f" WHERE {predicate_sql}" if str(predicate_sql or "").strip() else ""
        return f"SELECT {cols_sql} FROM {fq}{where}"

    def iter_read_batches(
        self,
        raw_conn: Any,
        select_sql: str,
        batch_size: int,
        cancel_token: CancelToken,
    ) -> Iterator[List[List[Any]]]:
        cur = raw_conn.cursor()
        try:
            cur.execute(select_sql)
            while True:
                if cancel_token.abort_requested:
                    raise JobAbortedError("任务已强行中止")
                rows = cur.fetchmany(batch_size)
                if not rows:
                    break
                yield [list(r) for r in rows]
        finally:
            cur.close()

    def prepare_target_table(
        self,
        raw_conn: Any,
        *,
        schema_name: str,
        table_name: str,
        create_ddl: str,
        write_mode: str,
        delete_where_sql: str = "",
        auto_create: bool = True,
        is_resume: bool = False,
        truncate_method: str = "truncate",
        allow_empty_delete: bool = False,
    ) -> List[str]:
        """执行建表与写前清理；铁律：处于断点续跑 (is_resume=True) 时严禁执行清表/删表/删除动作!"""
        executed_sqls: List[str] = []
        fq = qualify_table(schema_name, table_name, self.dialect_name)
        mode = str(write_mode or "append").lower()
        trunc_m = str(truncate_method or "truncate").strip().lower()
        cur = raw_conn.cursor()
        current_sql = ""
        try:
            if not is_resume and mode == "recreate":
                drop_sql = f"DROP TABLE IF EXISTS {fq}"
                current_sql = drop_sql
                cur.execute(drop_sql)
                executed_sqls.append(drop_sql)
                current_sql = create_ddl
                cur.execute(create_ddl)
                executed_sqls.append(create_ddl)
            elif auto_create:
                try:
                    current_sql = create_ddl
                    cur.execute(create_ddl)
                    executed_sqls.append(create_ddl)
                except Exception as exc:
                    if "already exists" not in str(exc).lower() and "ora-00955" not in str(exc).lower():
                        _tag_exc(exc, stage="prepare", sql=current_sql)
                        raise

            if not is_resume:
                if mode == "truncate":
                    trunc_sql = f"DELETE FROM {fq}" if trunc_m == "delete" else self._truncate_sql(fq)
                    current_sql = trunc_sql
                    cur.execute(trunc_sql)
                    executed_sqls.append(trunc_sql)
                elif mode == "delete_insert":
                    clean_where = str(delete_where_sql or "").strip()
                    if not clean_where and not allow_empty_delete:
                        raise ValueError("「按条件先删后写」必须设置目标删除条件；如需清空整表请改用「清表重灌」")
                    if clean_where:
                        del_sql = f"DELETE FROM {fq} WHERE {clean_where}"
                    else:
                        del_sql = f"DELETE FROM {fq}"
                    current_sql = del_sql
                    cur.execute(del_sql)
                    executed_sqls.append(del_sql)

            if hasattr(raw_conn, "commit"):
                raw_conn.commit()
        except BaseException as exc:
            _tag_exc(exc, stage="prepare", sql=current_sql)
            if hasattr(raw_conn, "rollback"):
                try:
                    raw_conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            cur.close()
        return executed_sqls

    def _truncate_sql(self, fq_table: str) -> str:
        return f"TRUNCATE TABLE {fq_table}"

    def write_batch(
        self,
        raw_conn: Any,
        schema_name: str,
        table_name: str,
        target_cols: Sequence[str],
        rows: Sequence[Sequence[Any]],
        *,
        profile: Any = None,
    ) -> int:
        if not rows:
            return 0
        fq = qualify_table(schema_name, table_name, self.dialect_name)
        cols_sql = ", ".join(quote_ident(c, self.dialect_name) for c in target_cols)
        placeholders = ", ".join(["%s"] * len(target_cols))
        sql = f"INSERT INTO {fq} ({cols_sql}) VALUES ({placeholders})"
        cur = raw_conn.cursor()
        try:
            cur.executemany(sql, rows)
            if hasattr(raw_conn, "commit"):
                raw_conn.commit()
            return len(rows)
        except BaseException as exc:
            _tag_exc(exc, stage="write", sql=sql)
            if hasattr(raw_conn, "rollback"):
                try:
                    raw_conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            cur.close()

    def merge_staging_to_target(
        self,
        raw_conn: Any,
        *,
        schema_name: str,
        staging_table: str,
        target_table: str,
        target_cols: Sequence[str],
        key_cols: Sequence[str],
        conflict_mode: str = "update",
        has_physical_unique_key: Optional[bool] = None,
    ) -> str:
        """默认 ANSI MERGE INTO 集合级合并（各子类可覆写为方言最优语法）."""
        _ = has_physical_unique_key
        dt = self.dialect_name
        fq_stg = qualify_table(schema_name, staging_table, dt)
        fq_tgt = qualify_table(schema_name, target_table, dt)
        keys = resolve_target_key_cols(key_cols, target_cols)
        if not keys:
            raise ValueError("主键合并模式 (STAGE_UPSERT) 必须至少指定 1 个主键列")
        cmode = "skip" if str(conflict_mode or "update").strip().lower() == "skip" else "update"
        key_lowers = {k.lower() for k in keys}
        non_keys = [c for c in target_cols if c.lower() not in key_lowers]
        on_clause = " AND ".join(f"t.{quote_ident(k, dt)} = s.{quote_ident(k, dt)}" for k in keys)
        cols_csv = ", ".join(quote_ident(c, dt) for c in target_cols)
        src_vals = ", ".join(f"s.{quote_ident(c, dt)}" for c in target_cols)
        if cmode == "update" and non_keys:
            set_clause = ", ".join(f"t.{quote_ident(c, dt)} = s.{quote_ident(c, dt)}" for c in non_keys)
            sql = (
                f"MERGE INTO {fq_tgt} t USING {fq_stg} s ON ({on_clause}) "
                f"WHEN MATCHED THEN UPDATE SET {set_clause} "
                f"WHEN NOT MATCHED THEN INSERT ({cols_csv}) VALUES ({src_vals})"
            )
        else:
            sql = (
                f"MERGE INTO {fq_tgt} t USING {fq_stg} s ON ({on_clause}) "
                f"WHEN NOT MATCHED THEN INSERT ({cols_csv}) VALUES ({src_vals})"
            )
        cur = raw_conn.cursor()
        try:
            cur.execute(sql)
            if hasattr(raw_conn, "commit"):
                raw_conn.commit()
        except BaseException as exc:
            _tag_exc(exc, stage="merge", sql=sql)
            if hasattr(raw_conn, "rollback"):
                try:
                    raw_conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            cur.close()
        return sql

    def drop_table_if_exists(self, raw_conn: Any, schema_name: str, table_name: str) -> None:
        fq = qualify_table(schema_name, table_name, self.dialect_name)
        cur = raw_conn.cursor()
        try:
            cur.execute(f"DROP TABLE IF EXISTS {fq}")
            if hasattr(raw_conn, "commit"):
                raw_conn.commit()
        except Exception:
            pass
        finally:
            cur.close()

    def execute_in_db_pushdown(
        self,
        raw_conn: Any,
        *,
        src_schema: str,
        src_table: str,
        tgt_schema: str,
        tgt_table: str,
        select_exprs: Sequence[str],
        target_cols: Sequence[str],
        predicate_sql: str = "",
    ) -> Tuple[int, str]:
        """Tier 0：同实例服务端直传（零字节经过本机网卡与内存）."""
        dt = self.dialect_name
        fq_src = qualify_table(src_schema, src_table, dt)
        fq_tgt = qualify_table(tgt_schema, tgt_table, dt)
        tgt_csv = ", ".join(quote_ident(c, dt) for c in target_cols)
        sel_csv = ", ".join(select_exprs)
        where = f" WHERE {predicate_sql}" if str(predicate_sql or "").strip() else ""
        sql = f"INSERT INTO {fq_tgt} ({tgt_csv}) SELECT {sel_csv} FROM {fq_src}{where}"
        cur = raw_conn.cursor()
        try:
            cur.execute(sql)
            rc = int(getattr(cur, "rowcount", 0) or 0)
            if hasattr(raw_conn, "commit"):
                raw_conn.commit()
            if rc < 0:
                cur.execute(f"SELECT COUNT(*) FROM {fq_src}{where}")
                r = cur.fetchone()
                rc = int(r[0] or 0) if r else 0
            return rc, sql
        except BaseException as exc:
            _tag_exc(exc, stage="write", sql=sql)
            if hasattr(raw_conn, "rollback"):
                try:
                    raw_conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            cur.close()


def run_decoupled_db2db_table(
    ctx: Any,
    *,
    src_conn_id: str,
    tgt_conn_id: str,
    src_adapter: BaseProtocolAdapter,
    tgt_adapter: BaseProtocolAdapter,
    src_schema: str,
    src_table: str,
    tgt_schema: str,
    tgt_table: str,
    select_exprs: Sequence[str],
    target_cols: Sequence[str],
    create_ddl: str,
    write_mode: str,
    delete_where_sql: str,
    key_cols: Sequence[str],
    shards: Sequence[Dict[str, Any]],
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
    on_shard_update: Optional[Callable[[Dict[str, Any]], None]] = None,
    on_progress: Optional[Callable[[int, int, int], None]] = None,
    on_read_progress: Optional[Callable[[int, int, int], None]] = None,
    on_spill_progress: Optional[Callable[[int], None]] = None,
    on_log_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    diag_tracer: Any = None,
    secrets: Sequence[str] = (),
) -> Dict[str, Any]:
    """读写解耦有界背压管道：支持 R 路并发读 + 单流扇出 W 路并发写 + 满内存自动硬盘中转 + 临时表高速 STAGE_UPSERT."""
    tgt_prof = ctx.connection_hub.require_profile(tgt_conn_id)
    src_prof = ctx.connection_hub.require_profile(src_conn_id)
    batch_size = int(perf_cfg.get("batch_size") or 5000)
    mem_budget_bytes = max(32, int(perf_cfg.get("memory_budget_mb") or 512)) * 1024 * 1024
    disk_spill_enabled = bool(perf_cfg.get("disk_spill_enabled", False))
    disk_spill_limit_bytes = max(1, int(perf_cfg.get("disk_spill_limit_gb") or 64)) * 1024 * 1024 * 1024
    if disk_spill_enabled:
        max_queue_items = max(64, min(16384, (mem_budget_bytes + min(disk_spill_limit_bytes, 32 * 1024 * 1024 * 1024)) // max(1, batch_size * 256)))
    else:
        max_queue_items = max(4, mem_budget_bytes // max(1, batch_size * 256))
    lag_limit_ms = int(perf_cfg.get("lag_limit_ms") or 0)
    shard_sleep_ms = int(perf_cfg.get("shard_sleep_ms") or 0)

    table_key = f"{src_schema}.{src_table}" if src_schema else src_table
    tgt_key = f"{tgt_schema}.{tgt_table}" if tgt_schema else tgt_table
    sql_proofs: List[str] = []
    error_details: List[Dict[str, Any]] = []
    mode = str(write_mode or "append").lower()
    use_staging = mode == "upsert"
    write_table = f"_dog_stg_{uuid.uuid4().hex[:8]}" if use_staging else tgt_table
    pending_shards = [s for s in shards if s.get("status") != "done"]
    diag_on = bool(diag_tracer is not None and getattr(diag_tracer, "enabled", False))

    def _trace(
        level: str,
        stage: str,
        op: str,
        message: str,
        *,
        shard_label: str = "",
        duration_ms: int = 0,
        rows: int = 0,
        bytes_count: int = 0,
        sql: str = "",
        detail: str = "",
        sqlstate: str = "",
        meta: Optional[Dict[str, Any]] = None,
        sample_fast: bool = False,
    ) -> None:
        if not diag_on:
            return
        try:
            diag_tracer.record_op(
                level,
                stage,
                op,
                message,
                source="python",
                table_key=table_key,
                shard_label=shard_label,
                duration_ms=duration_ms,
                rows=rows,
                bytes_count=bytes_count,
                sql=sql,
                detail=detail,
                sqlstate=sqlstate,
                meta=meta,
                sample_fast=sample_fast,
            )
        except Exception:
            pass

    def _emit_log(level: str, stage: str, message: str, *, shard_label: str = "", sql: str = "", detail: str = "", sqlstate: str = "", hint: str = "") -> None:
        if on_log_event is None:
            return
        try:
            on_log_event(
                {
                    "level": level,
                    "stage": stage,
                    "table_key": table_key,
                    "shard_label": shard_label,
                    "message": message,
                    "sql": sql,
                    "detail": detail,
                    "sqlstate": sqlstate,
                    "hint": hint,
                }
            )
        except Exception:
            pass

    # 1. 目标表准备（断点续跑严格禁清表/禁重建）
    eff_write_part_keys: Sequence[str] = () if use_staging else tuple(target_partition_keys or ())
    eff_write_table_cols: Sequence[Dict[str, Any]] = () if use_staging else tuple(target_table_columns or ())
    is_inceptor_target = tgt_adapter.dialect_name == "INCEPTOR"
    inceptor_table_state: Any = None
    if is_inceptor_target:
        from .inceptor import InceptorTableWriteState

        inceptor_table_state = InceptorTableWriteState()
    prep_t0 = time.perf_counter()
    prep_sql_cur = ""
    try:
        with open_writable_conn(ctx, tgt_conn_id, timeout_sec=120) as tconn:
            if is_inceptor_target:
                prep_sqls = tgt_adapter.prepare_target_table(
                    tconn,
                    schema_name=tgt_schema,
                    table_name=tgt_table,
                    create_ddl=create_ddl,
                    write_mode=("append" if use_staging else mode),
                    delete_where_sql=delete_where_sql,
                    auto_create=auto_create,
                    is_resume=is_resume,
                    target_partition_keys=target_partition_keys,
                    truncate_method=truncate_method,
                    allow_empty_delete=allow_empty_delete,
                )
            else:
                prep_sqls = tgt_adapter.prepare_target_table(
                    tconn,
                    schema_name=tgt_schema,
                    table_name=tgt_table,
                    create_ddl=create_ddl,
                    write_mode=("append" if use_staging else mode),
                    delete_where_sql=delete_where_sql,
                    auto_create=auto_create,
                    is_resume=is_resume,
                    truncate_method=truncate_method,
                    allow_empty_delete=allow_empty_delete,
                )
            sql_proofs.extend(prep_sqls)
            if prep_sqls:
                _emit_log("INFO", "prepare", f"目标表准备完成（已执行 {len(prep_sqls)} 条准备语句）", sql=prep_sqls[-1])
            _trace(
                "INFO",
                "prepare",
                "prepare_target",
                f"目标表准备完成 ({len(prep_sqls)} 条语句, staging={use_staging}, mode={mode}, {int((time.perf_counter() - prep_t0) * 1000)} ms)",
                duration_ms=int((time.perf_counter() - prep_t0) * 1000),
                sql=prep_sqls[-1] if prep_sqls else "",
                meta={"stmt_count": len(prep_sqls), "use_staging": use_staging, "write_mode": mode},
            )
            if use_staging:
                stg_fallback_type = "STRING" if is_inceptor_target else "TEXT"
                stg_ddl = build_create_table_ddl(
                    tgt_schema,
                    write_table,
                    [{"target_column": c, "target_type": stg_fallback_type} for c in target_cols],
                    tgt_adapter.dialect_name,
                )
                # 复用正式表 DDL 替换表名以精确保留列类型（去掉目标表可能冲突的约束名）
                stg_ddl_exact = create_ddl.replace(
                    qualify_table(tgt_schema, tgt_table, tgt_adapter.dialect_name),
                    qualify_table(tgt_schema, write_table, tgt_adapter.dialect_name),
                    1,
                )
                tgt_adapter.drop_table_if_exists(tconn, tgt_schema, write_table)
                prep_sql_cur = stg_ddl_exact if stg_ddl_exact != create_ddl else stg_ddl
                if hasattr(tconn, "execute_statement"):
                    tconn.execute_statement(prep_sql_cur)
                elif hasattr(tconn, "execute_query") and not hasattr(tconn, "cursor"):
                    tconn.execute_query(prep_sql_cur, max_rows=1)
                else:
                    cur = tconn.cursor()
                    try:
                        cur.execute(prep_sql_cur)
                        if hasattr(tconn, "commit"):
                            tconn.commit()
                    finally:
                        cur.close()
                sql_proofs.append(f"-- 创建高速临时表 {write_table}\n{prep_sql_cur}")
                _emit_log("INFO", "prepare", f"已创建主键合并临时表 {write_table}", sql=prep_sql_cur)
    except Exception as prep_exc:
        prep_ms = int((time.perf_counter() - prep_t0) * 1000)
        failed_sql = str(getattr(prep_exc, "_dm_failed_sql", "") or prep_sql_cur or create_ddl or "").strip()
        if failed_sql and failed_sql not in sql_proofs:
            sql_proofs.append(f"-- [执行失败 SQL]\n{failed_sql}")
        ed = extract_exception_diagnostics(
            prep_exc,
            stage="prepare",
            table_key=table_key,
            tgt_key=tgt_key,
            sql=failed_sql,
            elapsed_ms=prep_ms,
            secrets=secrets,
        )
        error_details.append(ed)
        _emit_log(
            "ERROR",
            "prepare",
            f"目标表准备阶段失败: {ed['message']}",
            sql=ed["sql"],
            detail=ed["db_detail"] or ed["cause"],
            sqlstate=ed["sqlstate"],
            hint=ed["hint"],
        )
        if on_shard_update and pending_shards:
            first_sh = pending_shards[0]
            on_shard_update(
                {
                    **first_sh,
                    "status": "failed",
                    "rows_done": 0,
                    "bytes_done": 0,
                    "elapsed_ms": prep_ms,
                    "error_msg": f"[目标建表/清理] {ed['message']}",
                }
            )
        return {
            "rows_done": 0,
            "bytes_done": 0,
            "done_shards": 0,
            "failed_shards": max(1, len(pending_shards)),
            "sql_proofs": sql_proofs,
            "errors": [f"[目标建表/清理] {ed['message']}"],
            "error_details": error_details,
        }

    total_rows = 0
    total_bytes = 0
    done_shards = 0
    failed_shards = 0
    errors: List[str] = []

    # 2. Tier 0 同实例服务端内推快速路径
    if (
        len(pending_shards) == 1
        and pending_shards[0].get("strategy") == "in_db_pushdown"
        and not row_transformer
        and src_conn_id == tgt_conn_id
    ):
        sh = pending_shards[0]
        t0 = time.perf_counter()
        if on_shard_update:
            on_shard_update({**sh, "status": "running", "rows_done": 0, "bytes_done": 0})
        try:
            with open_writable_conn(ctx, tgt_conn_id, timeout_sec=300) as conn:
                hkey = cancel_token.register_handle(conn, tgt_adapter.dialect_name)
                try:
                    if is_inceptor_target:
                        rc, push_sql = tgt_adapter.execute_in_db_pushdown(
                            conn,
                            src_schema=src_schema,
                            src_table=src_table,
                            tgt_schema=tgt_schema,
                            tgt_table=write_table,
                            select_exprs=select_exprs,
                            target_cols=target_cols,
                            predicate_sql=str(sh.get("predicate_sql") or ""),
                            target_partition_keys=eff_write_part_keys,
                            target_table_columns=eff_write_table_cols,
                        )
                    else:
                        rc, push_sql = tgt_adapter.execute_in_db_pushdown(
                            conn,
                            src_schema=src_schema,
                            src_table=src_table,
                            tgt_schema=tgt_schema,
                            tgt_table=write_table,
                            select_exprs=select_exprs,
                            target_cols=target_cols,
                            predicate_sql=str(sh.get("predicate_sql") or ""),
                        )
                finally:
                    cancel_token.unregister_handle(hkey)
            sql_proofs.append(push_sql)
            total_rows += rc
            done_shards += 1
            push_ms = int((time.perf_counter() - t0) * 1000)
            _trace("INFO", "write", "in_db_pushdown", f"同实例服务端库内直传完成: {rc:,} 行 ({push_ms} ms)", shard_label=str(sh.get("label") or ""), duration_ms=push_ms, rows=rc, bytes_count=rc * 64, sql=push_sql)
            if diag_on:
                diag_tracer.record_shard_profile(
                    {
                        "source": "python",
                        "table_key": table_key,
                        "shard_id": str(sh.get("shard_id") or ""),
                        "shard_idx": int(sh.get("shard_idx") or 0),
                        "label": str(sh.get("label") or "库内直传"),
                        "partition_name": str(sh.get("partition_name") or ""),
                        "predicate_sql": str(sh.get("predicate_sql") or ""),
                        "status": "done",
                        "elapsed_ms": push_ms,
                        "write_ms": push_ms,
                        "rows_read": rc,
                        "rows_done": rc,
                        "bytes_read": rc * 64,
                        "bytes_done": rc * 64,
                        "mb_per_sec": round(((rc * 64) / (1024 * 1024)) / max(0.001, push_ms / 1000.0), 2),
                        "rows_per_sec": int(round(rc / max(0.001, push_ms / 1000.0))),
                        "sql": push_sql,
                        "notes": ["Tier 0 同实例服务端内推"],
                        "error_msg": "",
                    }
                )
            if on_progress:
                on_progress(rc, rc * 64, 0)
            if on_shard_update:
                on_shard_update(
                    {
                        **sh,
                        "status": "done",
                        "rows_done": rc,
                        "bytes_done": rc * 64,
                        "elapsed_ms": push_ms,
                    }
                )
        except Exception as exc:
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            failed_shards += 1
            ed = extract_exception_diagnostics(
                exc,
                stage="write",
                table_key=table_key,
                tgt_key=tgt_key,
                shard_idx=sh.get("shard_idx"),
                shard_label=str(sh.get("label") or ""),
                partition_name=str(sh.get("partition_name") or ""),
                predicate_sql=str(sh.get("predicate_sql") or ""),
                sql=str(getattr(exc, "_dm_failed_sql", "") or ""),
                elapsed_ms=elapsed_ms,
                secrets=secrets,
            )
            error_details.append(ed)
            errors.append(f"{sh.get('label') or '库内直传'}: {ed['message']}")
            _emit_log(
                "ERROR",
                ed["stage"],
                f"同实例库内直传失败: {ed['message']}",
                shard_label=str(sh.get("label") or ""),
                sql=ed["sql"],
                detail=ed["db_detail"] or ed["cause"],
                sqlstate=ed["sqlstate"],
                hint=ed["hint"],
            )
            if on_shard_update:
                on_shard_update({**sh, "status": "failed", "elapsed_ms": elapsed_ms, "error_msg": ed["message"]})
            if use_staging:
                with open_writable_conn(ctx, tgt_conn_id) as tc:
                    tgt_adapter.drop_table_if_exists(tc, tgt_schema, write_table)
            return {
                "rows_done": total_rows,
                "bytes_done": total_bytes,
                "done_shards": done_shards,
                "failed_shards": failed_shards,
                "sql_proofs": sql_proofs,
                "errors": errors,
                "error_details": error_details,
            }
    else:
        # 3. 读写解耦有界背压管道（支持 PG/DWS 真 COPY 流直通 + 多片并行或单流扇出多写）
        eff_readers = max(1, min(int(perf_cfg.get("reader_concurrency") or 2), max(1, len(pending_shards))))
        eff_writers = max(1, min(int(perf_cfg.get("writer_concurrency") or 4), tgt_adapter.max_writer_concurrency))
        chunk_bytes = max(1, int(perf_cfg.get("chunk_bytes_mb") or 8)) * 1024 * 1024
        commit_bytes = max(8, int(perf_cfg.get("commit_bytes_mb") or 64)) * 1024 * 1024
        use_native_copy_pipe = (
            row_transformer is None
            and bool(getattr(src_adapter, "supports_native_copy_pipe", False))
            and bool(getattr(tgt_adapter, "supports_native_copy_pipe", False))
            and hasattr(tgt_adapter, "stream_copy_pipe_shard")
        )
        stats_lock = threading.Lock()
        in_flight_bytes = [0]
        spilled_bytes = [0]
        lag_probe_enabled = [lag_limit_ms > 0]
        spill_arena: Optional[_PythonSpillArena] = _PythonSpillArena() if disk_spill_enabled else None

        def _process_single_shard(sh: Dict[str, Any]) -> None:
            nonlocal total_rows, total_bytes, done_shards, failed_shards
            if cancel_token.pause_requested or cancel_token.abort_requested:
                return
            t0 = time.perf_counter()
            pred = str(sh.get("predicate_sql") or "")
            part_name = str(sh.get("partition_name") or "")
            part_names = [str(p).strip() for p in (sh.get("partition_names") or []) if str(p or "").strip()]
            sample_sql = str(sh.get("table_sample_sql") or "")
            if part_names:
                sel_sqls = [
                    src_adapter.build_select_sql(
                        src_schema, src_table, select_exprs, pred, partition_name=pn
                    )
                    for pn in part_names
                ]
            else:
                sel_sqls = [
                    src_adapter.build_select_sql(
                        src_schema,
                        src_table,
                        select_exprs,
                        pred,
                        partition_name=part_name,
                        table_sample_sql=sample_sql,
                    )
                ]
            sel_sql = sel_sqls[0]
            with stats_lock:
                for proof_s in sel_sqls:
                    if len(sql_proofs) >= 8:
                        break
                    sql_proofs.append(proof_s)
            if on_shard_update:
                on_shard_update({**sh, "status": "running", "rows_done": 0, "bytes_done": 0})

            # 若仅 1 个分片且目标支持多并发写，则该分片采用 1-to-N 扇出队列并行写
            fanout_writers = eff_writers if len(pending_shards) == 1 else max(1, eff_writers // eff_readers)
            fanout_writers = min(fanout_writers, tgt_adapter.max_writer_concurrency)

            # 快速通道：内置 PG/DWS -> PG/DWS 无脱敏真 COPY TO STDOUT -> COPY FROM STDIN 零解析管道
            if use_native_copy_pipe:
                try:
                    sh_rows, sh_bytes = tgt_adapter.stream_copy_pipe_shard(
                        ctx,
                        src_conn_id=src_conn_id,
                        tgt_conn_id=tgt_conn_id,
                        select_sql=sel_sql,
                        select_sqls=sel_sqls,
                        tgt_schema=tgt_schema,
                        write_table=write_table,
                        target_cols=target_cols,
                        fanout_writers=fanout_writers,
                        chunk_bytes=chunk_bytes,
                        commit_bytes=commit_bytes,
                        mem_budget_bytes=max(32 * 1024 * 1024, mem_budget_bytes // eff_readers),
                        cancel_token=cancel_token,
                        on_progress=on_progress,
                        on_read_progress=on_read_progress,
                    )
                    elapsed_ms = int((time.perf_counter() - t0) * 1000)
                    _trace(
                        "INFO",
                        "copy_pipe",
                        "py_copy_pipe_shard",
                        f"内置 COPY 流直通分片完成: {sh_rows:,} 行 / {sh_bytes / (1024 * 1024):.2f} MB ({elapsed_ms} ms)",
                        shard_label=str(sh.get("label") or ""),
                        duration_ms=elapsed_ms,
                        rows=sh_rows,
                        bytes_count=sh_bytes,
                        sql=sel_sql,
                    )
                    if diag_on:
                        diag_tracer.record_shard_profile(
                            {
                                "source": "python",
                                "table_key": table_key,
                                "shard_id": str(sh.get("shard_id") or ""),
                                "shard_idx": int(sh.get("shard_idx") or 0),
                                "label": str(sh.get("label") or ""),
                                "partition_name": part_name or (",".join(part_names[:3]) if part_names else ""),
                                "predicate_sql": pred,
                                "status": "done",
                                "elapsed_ms": elapsed_ms,
                                "write_ms": elapsed_ms,
                                "rows_read": sh_rows,
                                "rows_done": sh_rows,
                                "bytes_read": sh_bytes,
                                "bytes_done": sh_bytes,
                                "mb_per_sec": round((sh_bytes / (1024 * 1024)) / max(0.001, elapsed_ms / 1000.0), 2),
                                "rows_per_sec": int(round(sh_rows / max(0.001, elapsed_ms / 1000.0))),
                                "sql": sel_sql,
                                "notes": ["内置 psycopg2 COPY 直通"],
                                "error_msg": "",
                            }
                        )
                    with stats_lock:
                        total_rows += sh_rows
                        total_bytes += sh_bytes
                        done_shards += 1
                    if on_shard_update:
                        on_shard_update(
                            {
                                **sh,
                                "status": "done",
                                "rows_done": sh_rows,
                                "bytes_done": sh_bytes,
                                "elapsed_ms": elapsed_ms,
                                "error_msg": "",
                            }
                        )
                    if shard_sleep_ms > 0 and not cancel_token.abort_requested:
                        time.sleep(shard_sleep_ms / 1000.0)
                    return
                except JobAbortedError:
                    elapsed_ms = int((time.perf_counter() - t0) * 1000)
                    if on_shard_update:
                        on_shard_update(
                            {
                                **sh,
                                "status": "pending",
                                "rows_done": 0,
                                "bytes_done": 0,
                                "elapsed_ms": elapsed_ms,
                                "error_msg": "",
                            }
                        )
                    return
                except Exception as pipe_exc:
                    if getattr(pipe_exc, "_fallback_to_cursor", False):
                        # 仅在尚未写出任何行且源端 COPY TO STDOUT 不支持时安全降级至游标读取
                        _trace(
                            "WARN",
                            "fallback",
                            "py_copy_pipe_fallback",
                            f"内置 COPY TO STDOUT 不可用，降级为流式游标读取: {pipe_exc}",
                            shard_label=str(sh.get("label") or ""),
                            sql=sel_sql,
                        )
                        _emit_log(
                            "WARN",
                            "copy_pipe",
                            f"源端 COPY TO STDOUT 不可用，自动降级为流式游标读取: {pipe_exc}",
                            shard_label=str(sh.get("label") or ""),
                            sql=sel_sql,
                        )
                    else:
                        elapsed_ms = int((time.perf_counter() - t0) * 1000)
                        ed = extract_exception_diagnostics(
                            pipe_exc,
                            stage="copy_pipe",
                            table_key=table_key,
                            tgt_key=tgt_key,
                            shard_idx=sh.get("shard_idx"),
                            shard_label=str(sh.get("label") or ""),
                            partition_name=part_name or (",".join(part_names[:3]) if part_names else ""),
                            predicate_sql=pred,
                            sql=str(getattr(pipe_exc, "_dm_failed_sql", "") or sel_sql),
                            elapsed_ms=elapsed_ms,
                            secrets=secrets,
                        )
                        with stats_lock:
                            failed_shards += 1
                            errors.append(f"{sh.get('label')}: {ed['message']}")
                            error_details.append(ed)
                        _emit_log(
                            "ERROR",
                            ed["stage"],
                            f"分片 COPY 直通失败: {ed['message']}",
                            shard_label=str(sh.get("label") or ""),
                            sql=ed["sql"],
                            detail=ed["db_detail"] or ed["cause"],
                            sqlstate=ed["sqlstate"],
                            hint=ed["hint"],
                        )
                        if on_shard_update:
                            on_shard_update(
                                {
                                    **sh,
                                    "status": "failed",
                                    "rows_done": 0,
                                    "bytes_done": 0,
                                    "elapsed_ms": elapsed_ms,
                                    "error_msg": ed["message"],
                                }
                            )
                        return

            chunk_q: "queue.Queue[Optional[Tuple[Optional[List[List[Any]]], Optional[str], int]]]" = queue.Queue(maxsize=max_queue_items)
            writer_err: List[BaseException] = []
            read_failed_evt = threading.Event()
            src_conn_lock = threading.Lock()
            src_conn_ref: List[Optional[Tuple[Any, Any]]] = [None]
            shard_rows = [0]
            shard_bytes = [0]
            shard_read_rows = [0]
            shard_read_bytes = [0]
            active_read_sql = [sel_sql]
            sh_lbl = str(sh.get("label") or "")
            sh_metrics = {
                "connect_ms": 0,
                "query_exec_ms": 0,
                "read_ms": 0,
                "transform_ms": 0,
                "write_ms": 0,
                "backpressure_wait_ms": 0,
                "backpressure_count": 0,
                "lock_wait_ms": 0,
                "spill_write_ms": 0,
                "spill_read_ms": 0,
                "spill_chunks": 0,
                "spill_bytes": 0,
                "retries": 0,
                "batches_read": 0,
                "batches_written": 0,
                "notes": [],
            }
            sh_m_lock = threading.Lock()

            def _add_sh_metric(key: str, delta: int) -> None:
                if not diag_on or delta <= 0:
                    return
                with sh_m_lock:
                    sh_metrics[key] = int(sh_metrics[key]) + int(delta)

            def _on_inceptor_diag(ev: Dict[str, Any]) -> None:
                if not diag_on:
                    return
                op_n = str(ev.get("op") or "")
                dur_v = int(ev.get("duration_ms") or 0)
                if op_n in ("inceptor_lock_retry", "inceptor_part_lock_wait"):
                    _add_sh_metric("lock_wait_ms", dur_v)
                if op_n == "inceptor_lock_retry":
                    _add_sh_metric("retries", 1)
                if op_n in ("inceptor_explode_downgrade", "inceptor_batch_bisect", "inceptor_stargate_20014"):
                    with sh_m_lock:
                        if len(sh_metrics["notes"]) < 12:
                            sh_metrics["notes"].append(op_n)
                _trace(
                    str(ev.get("level") or "DEBUG"),
                    str(ev.get("stage") or "write"),
                    op_n or "inceptor_op",
                    str(ev.get("message") or ""),
                    shard_label=sh_lbl,
                    duration_ms=dur_v,
                    rows=int(ev.get("rows") or 0),
                    bytes_count=int(ev.get("bytes") or 0),
                    sql=str(ev.get("sql") or ""),
                    meta=ev.get("meta"),
                    sample_fast=bool(ev.get("sample_fast", False)),
                )

            _trace("DEBUG", "extract", "shard_start", f"开始执行分片 {sh_lbl} (内置通道, 写扇出 {fanout_writers} 路)", shard_label=sh_lbl, sql=sel_sql, meta={"shard_idx": sh.get("shard_idx"), "fanout_writers": fanout_writers}, sample_fast=True)

            def _cancel_shard_source() -> None:
                with src_conn_lock:
                    entry = src_conn_ref[0]
                    src_conn_ref[0] = None
                if entry is not None:
                    rc, pg_c = entry
                    CancelToken._dispatch_cancel(rc, src_adapter.dialect_name, None, pg_c)

            def _writer_worker() -> None:
                last_lag_ts = time.monotonic()
                try:
                    w_conn_t0 = time.perf_counter()
                    with open_writable_conn(ctx, tgt_conn_id, timeout_sec=300) as wconn:
                        if diag_on:
                            wc_ms = int((time.perf_counter() - w_conn_t0) * 1000)
                            _add_sh_metric("connect_ms", wc_ms)
                            _trace("DEBUG", "connect", "py_tgt_connect", f"内置目标连接就绪 ({tgt_adapter.dialect_name}, {wc_ms} ms)", shard_label=sh_lbl, duration_ms=wc_ms, sample_fast=True)
                            if is_inceptor_target:
                                try:
                                    setattr(wconn, "_dm_diag_cb", _on_inceptor_diag)
                                except Exception:
                                    pass
                        whkey = cancel_token.register_handle(wconn, tgt_adapter.dialect_name)
                        try:
                            while True:
                                item = None
                                while True:
                                    if cancel_token.abort_requested:
                                        raise JobAbortedError("任务已强行中止")
                                    if writer_err or read_failed_evt.is_set():
                                        return
                                    try:
                                        item = chunk_q.get(timeout=0.2)
                                        break
                                    except queue.Empty:
                                        continue
                                ram_owed = [0]
                                pending_spill_path: Optional[str] = None
                                pending_spill_size = 0
                                try:
                                    if item is None:
                                        return
                                    mem_rows, spill_path, b_size = item
                                    if spill_path:
                                        pending_spill_path = spill_path
                                        pending_spill_size = b_size
                                    else:
                                        ram_owed[0] = b_size
                                    if cancel_token.abort_requested:
                                        raise JobAbortedError("任务已强行中止")
                                    if writer_err or read_failed_evt.is_set():
                                        return
                                    if spill_path:
                                        sr_t0 = time.perf_counter()
                                        batch_rows = _PythonSpillArena.load_and_unlink(spill_path)
                                        sr_ms = int((time.perf_counter() - sr_t0) * 1000)
                                        _add_sh_metric("spill_read_ms", sr_ms)
                                        _trace("DEBUG", "spill", "disk_spill_read", f"内置盘中转回读 {len(batch_rows)} 行 ({b_size / (1024 * 1024):.2f} MB, {sr_ms} ms)", shard_label=sh_lbl, duration_ms=sr_ms, rows=len(batch_rows), bytes_count=b_size, sample_fast=True)
                                        pending_spill_path = None
                                        with stats_lock:
                                            spilled_bytes[0] = max(0, spilled_bytes[0] - pending_spill_size)
                                            cur_spill = spilled_bytes[0]
                                            in_flight_bytes[0] += b_size
                                        pending_spill_size = 0
                                        ram_owed[0] = b_size
                                        if on_spill_progress:
                                            on_spill_progress(cur_spill)
                                    else:
                                        batch_rows = mem_rows or []
                                    # 限频主备延迟探测（最多每 5 秒一次，不支持时自动永久关闭，严禁每批往返！）
                                    if lag_probe_enabled[0] and (time.monotonic() - last_lag_ts) >= 5.0:
                                        last_lag_ts = time.monotonic()
                                        lag = probe_replication_lag_ms(wconn, tgt_adapter.dialect_name)
                                        if lag is None:
                                            lag_probe_enabled[0] = False
                                        elif lag > lag_limit_ms:
                                            sl_ms = int(min(2.0, lag / 1000.0) * 1000)
                                            _trace("WARN", "write", "py_lag_throttle", f"主备复制延迟 {lag} ms 超限 ({lag_limit_ms} ms)，休眠 {sl_ms} ms", shard_label=sh_lbl, duration_ms=sl_ms, meta={"lag_ms": lag, "limit_ms": lag_limit_ms})
                                            time.sleep(sl_ms / 1000.0)
                                    wb_t0 = time.perf_counter()
                                    if is_inceptor_target:
                                        total_batch_rows = max(1, len(batch_rows))
                                        inc_rows_accounted = [0]

                                        def _on_inc_subbatch(sub_rows: int) -> None:
                                            if sub_rows <= 0:
                                                return
                                            with stats_lock:
                                                sub_b = min(
                                                    ram_owed[0],
                                                    max(0, (b_size * sub_rows) // total_batch_rows),
                                                )
                                                ram_owed[0] = max(0, ram_owed[0] - sub_b)
                                                inc_rows_accounted[0] += sub_rows
                                                shard_rows[0] += sub_rows
                                                shard_bytes[0] += sub_b
                                                in_flight_bytes[0] = max(0, in_flight_bytes[0] - sub_b)
                                                cur_m = in_flight_bytes[0]
                                            if on_progress:
                                                on_progress(sub_rows, sub_b, cur_m)

                                        written = tgt_adapter.write_batch(
                                            wconn,
                                            tgt_schema,
                                            write_table,
                                            target_cols,
                                            batch_rows,
                                            profile=tgt_prof,
                                            target_partition_keys=eff_write_part_keys,
                                            target_table_columns=eff_write_table_cols,
                                            table_state=inceptor_table_state,
                                            cancel_token=cancel_token,
                                            on_batch_progress=_on_inc_subbatch,
                                        )
                                        wb_ms = int((time.perf_counter() - wb_t0) * 1000)
                                        _add_sh_metric("write_ms", wb_ms)
                                        _add_sh_metric("batches_written", 1)
                                        with stats_lock:
                                            rem_rows = max(0, written - inc_rows_accounted[0])
                                            rem_b = ram_owed[0]
                                            ram_owed[0] = 0
                                            shard_rows[0] += rem_rows
                                            shard_bytes[0] += rem_b
                                            in_flight_bytes[0] = max(0, in_flight_bytes[0] - rem_b)
                                            cur_mem = in_flight_bytes[0]
                                        if (rem_rows > 0 or rem_b > 0) and on_progress:
                                            on_progress(rem_rows, rem_b, cur_mem)
                                    else:
                                        written = tgt_adapter.write_batch(
                                            wconn,
                                            tgt_schema,
                                            write_table,
                                            target_cols,
                                            batch_rows,
                                            profile=tgt_prof,
                                        )
                                        wb_ms = int((time.perf_counter() - wb_t0) * 1000)
                                        _add_sh_metric("write_ms", wb_ms)
                                        _add_sh_metric("batches_written", 1)
                                        _trace("DEBUG", "write", "py_write_batch", f"内置批量写入 {written:,} 行 ({tgt_adapter.dialect_name}, {wb_ms} ms)", shard_label=sh_lbl, duration_ms=wb_ms, rows=written, bytes_count=b_size, sample_fast=True)
                                        with stats_lock:
                                            rem_b = ram_owed[0]
                                            ram_owed[0] = 0
                                            shard_rows[0] += written
                                            shard_bytes[0] += rem_b
                                            in_flight_bytes[0] = max(0, in_flight_bytes[0] - rem_b)
                                            cur_mem = in_flight_bytes[0]
                                        if on_progress:
                                            on_progress(written, rem_b, cur_mem)
                                finally:
                                    if pending_spill_path:
                                        _PythonSpillArena.safe_unlink(pending_spill_path)
                                    if pending_spill_size > 0:
                                        with stats_lock:
                                            spilled_bytes[0] = max(0, spilled_bytes[0] - pending_spill_size)
                                            cur_sp = spilled_bytes[0]
                                        if on_spill_progress:
                                            on_spill_progress(cur_sp)
                                    if ram_owed[0] > 0:
                                        with stats_lock:
                                            in_flight_bytes[0] = max(0, in_flight_bytes[0] - ram_owed[0])
                                            ram_owed[0] = 0
                                    chunk_q.task_done()
                        finally:
                            cancel_token.unregister_handle(whkey)
                except BaseException as exc:
                    _tag_exc(
                        exc,
                        stage="write",
                        sql=f"INSERT INTO {qualify_table(tgt_schema, write_table, tgt_adapter.dialect_name)} ({', '.join(target_cols)})",
                    )
                    writer_err.append(exc)
                    _cancel_shard_source()

            w_threads = [threading.Thread(target=_writer_worker, daemon=True) for _ in range(fanout_writers)]
            for wt in w_threads:
                wt.start()

            read_exc: Optional[BaseException] = None
            try:
                r_conn_t0 = time.perf_counter()
                with open_readonly_conn(ctx, src_conn_id, timeout_sec=300) as rconn:
                    if diag_on:
                        rc_ms = int((time.perf_counter() - r_conn_t0) * 1000)
                        _add_sh_metric("connect_ms", rc_ms)
                        _trace("DEBUG", "connect", "py_src_connect", f"内置源连接就绪 ({src_adapter.dialect_name}, {rc_ms} ms)", shard_label=sh_lbl, duration_ms=rc_ms, sample_fast=True)
                    rhkey = cancel_token.register_handle(rconn, src_adapter.dialect_name)
                    src_pg_cancel = snapshot_pg_cancel_handle(rconn, src_adapter.dialect_name)
                    with src_conn_lock:
                        src_conn_ref[0] = (rconn, src_pg_cancel)
                    try:
                        for cur_sel_sql in sel_sqls:
                            active_read_sql[0] = cur_sel_sql
                            batch_iter = iter(src_adapter.iter_read_batches(rconn, cur_sel_sql, batch_size, cancel_token))
                            first_batch_for_sql = True
                            while True:
                                fetch_t0 = time.perf_counter()
                                try:
                                    raw_batch = next(batch_iter)
                                except StopIteration:
                                    break
                                fetch_ms = int((time.perf_counter() - fetch_t0) * 1000)
                                if diag_on:
                                    _add_sh_metric("read_ms", fetch_ms)
                                    _add_sh_metric("batches_read", 1)
                                    if first_batch_for_sql:
                                        first_batch_for_sql = False
                                        _add_sh_metric("query_exec_ms", fetch_ms)
                                        _trace("DEBUG", "extract", "py_query_first_batch", f"源端首批返回 {len(raw_batch):,} 行 ({fetch_ms} ms)", shard_label=sh_lbl, duration_ms=fetch_ms, rows=len(raw_batch), sql=cur_sel_sql, sample_fast=True)
                                    else:
                                        _trace("DEBUG", "extract", "py_fetch_batch", f"源端分批拉取 {len(raw_batch):,} 行 ({fetch_ms} ms)", shard_label=sh_lbl, duration_ms=fetch_ms, rows=len(raw_batch), sample_fast=True)
                                if writer_err:
                                    raise writer_err[0]
                                if cancel_token.abort_requested:
                                    raise JobAbortedError("任务已强行中止")
                                if row_transformer is not None:
                                    tf_t0 = time.perf_counter()
                                    try:
                                        out_batch = [row_transformer(r) for r in raw_batch]
                                    except Exception as tf_exc:
                                        _tag_exc(tf_exc, stage="transform", sql=cur_sel_sql)
                                        raise
                                    if diag_on:
                                        _add_sh_metric("transform_ms", int((time.perf_counter() - tf_t0) * 1000))
                                else:
                                    out_batch = raw_batch
                                b_size = estimate_batch_bytes(out_batch)
                                batch_len = len(out_batch)
                                shard_read_bytes[0] += b_size
                                # 字节配额背压 + 极速模式满内存自动溢出本机硬盘中转（严格同时守护内存上限与硬盘中转空间上限）
                                bp_t0: Optional[float] = None
                                while not cancel_token.abort_requested and not writer_err:
                                    cur_ram_b = in_flight_bytes[0]
                                    cur_sp_b = spilled_bytes[0]
                                    if cur_ram_b == 0 or (cur_ram_b + b_size <= mem_budget_bytes):
                                        break
                                    if spill_arena is not None and (
                                        (cur_ram_b == 0 and cur_sp_b == 0)
                                        or (cur_sp_b + b_size <= disk_spill_limit_bytes)
                                    ):
                                        break
                                    if bp_t0 is None:
                                        bp_t0 = time.perf_counter()
                                    time.sleep(0.02)
                                if bp_t0 is not None and diag_on:
                                    bp_ms = int((time.perf_counter() - bp_t0) * 1000)
                                    if bp_ms >= 5:
                                        _add_sh_metric("backpressure_wait_ms", bp_ms)
                                        _add_sh_metric("backpressure_count", 1)
                                        if bp_ms >= 50:
                                            _trace("DEBUG", "backpressure", "backpressure_wait", f"下游写入反压，源端等待 {bp_ms} ms (队列 {chunk_q.qsize()})", shard_label=sh_lbl, duration_ms=bp_ms, bytes_count=b_size, meta={"queue_depth": chunk_q.qsize()}, sample_fast=True)
                                if writer_err:
                                    raise writer_err[0]
                                if cancel_token.abort_requested:
                                    raise JobAbortedError("任务已强行中止")

                                q_item: Tuple[Optional[List[List[Any]]], Optional[str], int]
                                is_spilled = False
                                sp_path: Optional[str] = None
                                cur_ram_now = in_flight_bytes[0]
                                cur_sp_now = spilled_bytes[0]
                                should_spill = (
                                    spill_arena is not None
                                    and cur_ram_now > 0
                                    and (cur_ram_now + b_size > mem_budget_bytes)
                                    and ((cur_ram_now == 0 and cur_sp_now == 0) or (cur_sp_now + b_size <= disk_spill_limit_bytes))
                                )
                                if should_spill and spill_arena is not None:
                                    sw_t0 = time.perf_counter()
                                    sp_path = spill_arena.spill_batch(out_batch)
                                    sw_ms = int((time.perf_counter() - sw_t0) * 1000)
                                    del out_batch
                                    is_spilled = True
                                    _add_sh_metric("spill_write_ms", sw_ms)
                                    _add_sh_metric("spill_chunks", 1)
                                    _add_sh_metric("spill_bytes", b_size)
                                    _trace("DEBUG", "spill", "disk_spill_write", f"内置盘中转溢出 {batch_len:,} 行 ({b_size / (1024 * 1024):.2f} MB, {sw_ms} ms)", shard_label=sh_lbl, duration_ms=sw_ms, rows=batch_len, bytes_count=b_size, sample_fast=True)
                                    with stats_lock:
                                        spilled_bytes[0] += b_size
                                        shard_read_rows[0] += batch_len
                                        cur_mem = in_flight_bytes[0]
                                        cur_sp = spilled_bytes[0]
                                    q_item = (None, sp_path, b_size)
                                    if on_spill_progress:
                                        on_spill_progress(cur_sp)
                                else:
                                    with stats_lock:
                                        in_flight_bytes[0] += b_size
                                        shard_read_rows[0] += batch_len
                                        cur_mem = in_flight_bytes[0]
                                    q_item = (out_batch, None, b_size)

                                if on_read_progress:
                                    on_read_progress(batch_len, b_size, cur_mem)
                                while True:
                                    if writer_err or cancel_token.abort_requested:
                                        if is_spilled:
                                            if sp_path:
                                                _PythonSpillArena.safe_unlink(sp_path)
                                            with stats_lock:
                                                spilled_bytes[0] = max(0, spilled_bytes[0] - b_size)
                                                c_sp = spilled_bytes[0]
                                            if on_spill_progress:
                                                on_spill_progress(c_sp)
                                        else:
                                            with stats_lock:
                                                in_flight_bytes[0] = max(0, in_flight_bytes[0] - b_size)
                                        if writer_err:
                                            raise writer_err[0]
                                        raise JobAbortedError("任务已强行中止")
                                    try:
                                        chunk_q.put(q_item, timeout=0.2)
                                        break
                                    except queue.Full:
                                        continue
                    finally:
                        with src_conn_lock:
                            leftover = src_conn_ref[0]
                            src_conn_ref[0] = None
                        if leftover is not None and leftover[1] is not None:
                            leftover[1].release()
                        cancel_token.unregister_handle(rhkey)
            except BaseException as exc:
                _tag_exc(exc, stage="extract", sql=active_read_sql[0])
                read_exc = exc
                read_failed_evt.set()
            finally:
                def _drain_pending_batches() -> None:
                    while True:
                        try:
                            dropped = chunk_q.get_nowait()
                            if dropped is not None:
                                _, d_path, d_sz = dropped
                                if d_path:
                                    _PythonSpillArena.safe_unlink(d_path)
                                    with stats_lock:
                                        spilled_bytes[0] = max(0, spilled_bytes[0] - int(d_sz))
                                        c_sp = spilled_bytes[0]
                                    if on_spill_progress:
                                        on_spill_progress(c_sp)
                                else:
                                    with stats_lock:
                                        in_flight_bytes[0] = max(0, in_flight_bytes[0] - int(d_sz))
                            chunk_q.task_done()
                        except queue.Empty:
                            break

                def _send_abort_wakeups() -> None:
                    for _ in range(fanout_writers):
                        if not any(wt.is_alive() for wt in w_threads):
                            break
                        try:
                            chunk_q.put_nowait(None)
                        except queue.Full:
                            break

                aborted_or_err = bool(writer_err or read_exc is not None or cancel_token.abort_requested)
                if aborted_or_err:
                    _drain_pending_batches()
                    _send_abort_wakeups()
                else:
                    sentinels = 0
                    while sentinels < fanout_writers and any(wt.is_alive() for wt in w_threads):
                        if writer_err or cancel_token.abort_requested:
                            aborted_or_err = True
                            _drain_pending_batches()
                            _send_abort_wakeups()
                            break
                        try:
                            chunk_q.put(None, timeout=0.2)
                            sentinels += 1
                        except queue.Full:
                            continue

                if not aborted_or_err:
                    while any(wt.is_alive() for wt in w_threads):
                        if cancel_token.abort_requested or writer_err:
                            aborted_or_err = True
                            _drain_pending_batches()
                            _send_abort_wakeups()
                            break
                        for wt in w_threads:
                            if wt.is_alive():
                                wt.join(timeout=0.5)

                if any(wt.is_alive() for wt in w_threads):
                    deadline = time.monotonic() + 15.0
                    for wt in w_threads:
                        if wt.is_alive():
                            wt.join(timeout=max(0.1, deadline - time.monotonic()))

            if cancel_token.abort_requested:
                final_err = (
                    read_exc
                    if isinstance(read_exc, JobAbortedError)
                    else (writer_err[0] if writer_err else read_exc)
                )
                if final_err is None:
                    final_err = JobAbortedError("任务已强行中止")
            else:
                final_err = (writer_err[0] if writer_err else None) or read_exc
                if final_err is None and any(wt.is_alive() for wt in w_threads):
                    final_err = RuntimeError("写入线程未能正常退出，已阻断不完整分片提交")
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            if final_err is not None:
                is_abort = isinstance(final_err, JobAbortedError) or cancel_token.abort_requested
                ed_err: Optional[Dict[str, Any]] = None
                if not is_abort:
                    default_stg = "write" if writer_err else "extract"
                    ed_err = extract_exception_diagnostics(
                        final_err,
                        stage=default_stg,
                        table_key=table_key,
                        tgt_key=tgt_key,
                        shard_idx=sh.get("shard_idx"),
                        shard_label=str(sh.get("label") or ""),
                        partition_name=part_name or (",".join(part_names[:3]) if part_names else ""),
                        predicate_sql=pred,
                        sql=str(getattr(final_err, "_dm_failed_sql", "") or active_read_sql[0]),
                        rows_read=shard_read_rows[0],
                        rows_done=shard_rows[0],
                        elapsed_ms=elapsed_ms,
                        secrets=secrets,
                    )
                    with stats_lock:
                        failed_shards += 1
                        errors.append(f"{sh.get('label')}: {ed_err['message']}")
                        error_details.append(ed_err)
                    _emit_log(
                        "ERROR",
                        ed_err["stage"],
                        f"分片执行失败 ({ed_err['stage_label']}): {ed_err['message']}",
                        shard_label=str(sh.get("label") or ""),
                        sql=ed_err["sql"],
                        detail=ed_err["db_detail"] or ed_err["cause"],
                        sqlstate=ed_err["sqlstate"],
                        hint=ed_err["hint"],
                    )
                    _trace(
                        "ERROR",
                        ed_err["stage"],
                        "shard_failed",
                        f"分片执行失败 ({elapsed_ms} ms, {ed_err['stage_label']}): {ed_err['message']}",
                        shard_label=sh_lbl,
                        duration_ms=elapsed_ms,
                        rows=shard_rows[0],
                        bytes_count=shard_bytes[0],
                        sql=ed_err["sql"],
                        detail=ed_err["db_detail"] or ed_err["cause"],
                        sqlstate=ed_err["sqlstate"],
                    )
                if diag_on:
                    with sh_m_lock:
                        m_copy = dict(sh_metrics)
                    eff_b_f = shard_bytes[0] if shard_bytes[0] > 0 else shard_read_bytes[0]
                    diag_tracer.record_shard_profile(
                        {
                            "source": "python",
                            "table_key": table_key,
                            "shard_id": str(sh.get("shard_id") or ""),
                            "shard_idx": int(sh.get("shard_idx") or 0),
                            "label": sh_lbl,
                            "partition_name": part_name or (",".join(part_names[:3]) if part_names else ""),
                            "predicate_sql": pred,
                            "status": "pending" if is_abort else "failed",
                            "elapsed_ms": elapsed_ms,
                            **m_copy,
                            "rows_read": shard_read_rows[0],
                            "rows_done": 0 if is_abort else shard_rows[0],
                            "bytes_read": shard_read_bytes[0],
                            "bytes_done": 0 if is_abort else shard_bytes[0],
                            "mb_per_sec": round((eff_b_f / (1024 * 1024)) / max(0.001, elapsed_ms / 1000.0), 2),
                            "rows_per_sec": int(round(shard_rows[0] / max(0.001, elapsed_ms / 1000.0))),
                            "sql": active_read_sql[0],
                            "error_msg": "" if is_abort else (ed_err["message"] if ed_err else str(final_err)),
                        }
                    )
                if on_shard_update:
                    on_shard_update(
                        {
                            **sh,
                            "status": "pending" if is_abort else "failed",
                            "rows_done": 0 if is_abort else shard_rows[0],
                            "bytes_done": 0 if is_abort else shard_bytes[0],
                            "elapsed_ms": elapsed_ms,
                            "error_msg": "" if is_abort else (ed_err["message"] if ed_err else str(final_err)),
                        }
                    )
                return

            with stats_lock:
                total_rows += shard_rows[0]
                total_bytes += shard_bytes[0]
                done_shards += 1
            if diag_on:
                with sh_m_lock:
                    m_copy = dict(sh_metrics)
                _trace(
                    "INFO",
                    "finish",
                    "shard_done",
                    f"分片完成: {shard_rows[0]:,} 行 / {shard_bytes[0] / (1024 * 1024):.2f} MB, 总耗时 {elapsed_ms} ms (读 {m_copy['read_ms']} ms / 写 {m_copy['write_ms']} ms / 反压 {m_copy['backpressure_wait_ms']} ms / 连接 {m_copy['connect_ms']} ms)",
                    shard_label=sh_lbl,
                    duration_ms=elapsed_ms,
                    rows=shard_rows[0],
                    bytes_count=shard_bytes[0],
                )
                diag_tracer.record_shard_profile(
                    {
                        "source": "python",
                        "table_key": table_key,
                        "shard_id": str(sh.get("shard_id") or ""),
                        "shard_idx": int(sh.get("shard_idx") or 0),
                        "label": sh_lbl,
                        "partition_name": part_name or (",".join(part_names[:3]) if part_names else ""),
                        "predicate_sql": pred,
                        "status": "done",
                        "elapsed_ms": elapsed_ms,
                        **m_copy,
                        "rows_read": max(shard_read_rows[0], shard_rows[0]),
                        "rows_done": shard_rows[0],
                        "bytes_read": max(shard_read_bytes[0], shard_bytes[0]),
                        "bytes_done": shard_bytes[0],
                        "mb_per_sec": round((shard_bytes[0] / (1024 * 1024)) / max(0.001, elapsed_ms / 1000.0), 2),
                        "rows_per_sec": int(round(shard_rows[0] / max(0.001, elapsed_ms / 1000.0))),
                        "sql": sel_sql,
                        "error_msg": "",
                    }
                )
            if on_shard_update:
                on_shard_update(
                    {
                        **sh,
                        "status": "done",
                        "rows_done": shard_rows[0],
                        "bytes_done": shard_bytes[0],
                        "elapsed_ms": elapsed_ms,
                        "error_msg": "",
                    }
                )
            if shard_sleep_ms > 0 and not cancel_token.abort_requested:
                time.sleep(shard_sleep_ms / 1000.0)

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=eff_readers) as pool:
                futs = [pool.submit(_process_single_shard, sh) for sh in pending_shards]
                for f in futs:
                    f.result()
        finally:
            if spill_arena is not None:
                spill_arena.cleanup()
            if on_spill_progress:
                on_spill_progress(0)

    # 4. 若为 STAGE_UPSERT，全部切片落齐后执行服务端单句 MERGE 并清理临时表
    if use_staging:
        merge_t0 = time.perf_counter()
        try:
            if failed_shards == 0 and not cancel_token.abort_requested and not cancel_token.pause_requested:
                with open_writable_conn(ctx, tgt_conn_id, timeout_sec=300) as mconn:
                    mhkey = cancel_token.register_handle(mconn, tgt_adapter.dialect_name)
                    try:
                        if is_inceptor_target:
                            merge_sql = tgt_adapter.merge_staging_to_target(
                                mconn,
                                schema_name=tgt_schema,
                                staging_table=write_table,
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
                                staging_table=write_table,
                                target_table=tgt_table,
                                target_cols=target_cols,
                                key_cols=key_cols,
                                conflict_mode=upsert_conflict_mode,
                                has_physical_unique_key=has_physical_unique_key,
                            )
                        sql_proofs.append(merge_sql)
                        merge_ms = int((time.perf_counter() - merge_t0) * 1000)
                        _emit_log("INFO", "merge", f"临时表 {write_table} 主键合并至 {tgt_key} 完成", sql=merge_sql)
                        _trace("INFO", "merge", "staging_merge", f"临时表 {write_table} 主键合并至 {tgt_key} 完成 ({merge_ms} ms)", duration_ms=merge_ms, rows=total_rows, sql=merge_sql)
                    finally:
                        cancel_token.unregister_handle(mhkey)
        except Exception as merge_exc:
            merge_ms = int((time.perf_counter() - merge_t0) * 1000)
            failed_sql = str(getattr(merge_exc, "_dm_failed_sql", "") or "")
            if failed_sql:
                sql_proofs.append(f"-- [合并失败 SQL]\n{failed_sql}")
            ed = extract_exception_diagnostics(
                merge_exc,
                stage="merge",
                table_key=table_key,
                tgt_key=tgt_key,
                sql=failed_sql,
                rows_done=total_rows,
                elapsed_ms=merge_ms,
                secrets=secrets,
            )
            failed_shards += 1
            errors.append(f"[临时表合并] {ed['message']}")
            error_details.append(ed)
            _emit_log(
                "ERROR",
                "merge",
                f"临时表主键合并失败: {ed['message']}",
                sql=ed["sql"],
                detail=ed["db_detail"] or ed["cause"],
                sqlstate=ed["sqlstate"],
                hint=ed["hint"],
            )
        finally:
            try:
                with open_writable_conn(ctx, tgt_conn_id, timeout_sec=60) as dconn:
                    tgt_adapter.drop_table_if_exists(dconn, tgt_schema, write_table)
            except Exception:
                pass

    return {
        "rows_done": total_rows,
        "bytes_done": total_bytes,
        "done_shards": done_shards,
        "failed_shards": failed_shards,
        "sql_proofs": sql_proofs,
        "errors": errors,
        "error_details": error_details,
    }
