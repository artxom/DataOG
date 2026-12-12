"""可插拔数据库读写协议适配器抽象 (SPI)、双级取消令牌与读写解耦有界流式管道 (engines/base.py)."""

from __future__ import annotations

import concurrent.futures
import queue
import threading
import time
import uuid
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from ..db_session import cancel_raw_connection, open_readonly_conn, open_writable_conn, probe_replication_lag_ms
from ..type_mapper import build_create_table_ddl, normalize_dialect, qualify_table, quote_ident


class JobAbortedError(RuntimeError):
    """强行中止信号触发时中断分片执行."""


class CancelToken:
    """双级停止协调器：区分「安全暂停（在途分片自然提交）」与「秒级强停（取消服务端查询并回滚）」."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pause_event = threading.Event()
        self._abort_event = threading.Event()
        self._active_handles: Dict[int, Tuple[Any, str, Any]] = {}

    def register_handle(self, raw_conn: Any, db_type: str, stmt: Any = None) -> int:
        key = id(raw_conn)
        with self._lock:
            self._active_handles[key] = (raw_conn, db_type, stmt)
        return key

    def unregister_handle(self, key: int) -> None:
        with self._lock:
            self._active_handles.pop(key, None)

    def request_graceful_pause(self) -> None:
        self._pause_event.set()

    def request_force_abort(self) -> None:
        self._pause_event.set()
        self._abort_event.set()
        with self._lock:
            handles = list(self._active_handles.values())
        for raw_conn, db_type, stmt in handles:
            cancel_raw_connection(raw_conn, db_type, active_stmt=stmt)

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
            elif isinstance(cell, (bytes, bytearray)):
                total += len(cell)
            else:
                total += len(str(cell)) + 2
    return max(64, total)


def build_select_expressions(
    column_mappings: Sequence[Dict[str, Any]],
    derived_columns: Sequence[Dict[str, Any]],
    src_db_type: str,
    render_var_fn: Callable[[str], str],
) -> Tuple[List[str], List[str]]:
    """构造源端 SELECT 表达式（派生列直接下推源库）与目标列名清单."""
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
        select_exprs.append(quote_ident(sc, dt))
        target_cols.append(tc)

    for dcol in derived_columns or []:
        if not dcol.get("keep", True):
            continue
        expr = render_var_fn(str(dcol.get("expr") or "").strip())
        tc = str(dcol.get("target_column") or "").strip()
        if expr and tc:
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
    ) -> str:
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
    ) -> List[str]:
        """执行建表与写前清理；铁律：处于断点续跑 (is_resume=True) 时严禁执行清表/删表/删除动作!"""
        executed_sqls: List[str] = []
        fq = qualify_table(schema_name, table_name, self.dialect_name)
        mode = str(write_mode or "append").lower()
        cur = raw_conn.cursor()
        try:
            if not is_resume and mode == "recreate":
                drop_sql = f"DROP TABLE IF EXISTS {fq}"
                cur.execute(drop_sql)
                executed_sqls.append(drop_sql)
                cur.execute(create_ddl)
                executed_sqls.append(create_ddl)
            elif auto_create:
                try:
                    cur.execute(create_ddl)
                    executed_sqls.append(create_ddl)
                except Exception as exc:
                    if "already exists" not in str(exc).lower() and "ora-00955" not in str(exc).lower():
                        raise

            if not is_resume:
                if mode == "truncate":
                    trunc_sql = self._truncate_sql(fq)
                    cur.execute(trunc_sql)
                    executed_sqls.append(trunc_sql)
                elif mode == "delete_insert":
                    if str(delete_where_sql or "").strip():
                        del_sql = f"DELETE FROM {fq} WHERE {delete_where_sql}"
                    else:
                        del_sql = f"DELETE FROM {fq}"
                    cur.execute(del_sql)
                    executed_sqls.append(del_sql)

            if hasattr(raw_conn, "commit"):
                raw_conn.commit()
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
        except BaseException:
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
    ) -> str:
        """默认 ANSI MERGE INTO 集合级合并（各子类可覆写为方言最优语法）."""
        dt = self.dialect_name
        fq_stg = qualify_table(schema_name, staging_table, dt)
        fq_tgt = qualify_table(schema_name, target_table, dt)
        keys = [k for k in key_cols if k in target_cols]
        if not keys:
            raise ValueError("主键合并模式 (STAGE_UPSERT) 必须至少指定 1 个主键列")
        non_keys = [c for c in target_cols if c not in keys]
        on_clause = " AND ".join(f"t.{quote_ident(k, dt)} = s.{quote_ident(k, dt)}" for k in keys)
        cols_csv = ", ".join(quote_ident(c, dt) for c in target_cols)
        src_vals = ", ".join(f"s.{quote_ident(c, dt)}" for c in target_cols)
        if non_keys:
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
    on_shard_update: Optional[Callable[[Dict[str, Any]], None]] = None,
    on_progress: Optional[Callable[[int, int, int], None]] = None,
) -> Dict[str, Any]:
    """读写解耦有界背压管道：支持 R 路并发读 + 单流扇出 W 路并发写 + 临时表高速 STAGE_UPSERT."""
    tgt_prof = ctx.connection_hub.require_profile(tgt_conn_id)
    src_prof = ctx.connection_hub.require_profile(src_conn_id)
    batch_size = int(perf_cfg.get("batch_size") or 5000)
    mem_budget_bytes = max(32, int(perf_cfg.get("memory_budget_mb") or 512)) * 1024 * 1024
    max_queue_items = max(4, min(64, mem_budget_bytes // max(1, batch_size * 256)))
    lag_limit_ms = int(perf_cfg.get("lag_limit_ms") or 0)
    shard_sleep_ms = int(perf_cfg.get("shard_sleep_ms") or 0)

    sql_proofs: List[str] = []
    mode = str(write_mode or "append").lower()
    use_staging = mode == "upsert"
    write_table = f"_dog_stg_{uuid.uuid4().hex[:8]}" if use_staging else tgt_table

    # 1. 目标表准备（断点续跑严格禁清表/禁重建）
    with open_writable_conn(ctx, tgt_conn_id, timeout_sec=120) as tconn:
        prep_sqls = tgt_adapter.prepare_target_table(
            tconn,
            schema_name=tgt_schema,
            table_name=tgt_table,
            create_ddl=create_ddl,
            write_mode=("append" if use_staging else mode),
            delete_where_sql=delete_where_sql,
            auto_create=auto_create,
            is_resume=is_resume,
        )
        sql_proofs.extend(prep_sqls)
        if use_staging:
            stg_ddl = build_create_table_ddl(
                tgt_schema,
                write_table,
                [{"target_column": c, "target_type": "TEXT"} for c in target_cols],
                tgt_adapter.dialect_name,
            )
            # 复用正式表 DDL 替换表名以精确保留列类型（去掉目标表可能冲突的约束名）
            stg_ddl_exact = create_ddl.replace(
                qualify_table(tgt_schema, tgt_table, tgt_adapter.dialect_name),
                qualify_table(tgt_schema, write_table, tgt_adapter.dialect_name),
                1,
            )
            tgt_adapter.drop_table_if_exists(tconn, tgt_schema, write_table)
            cur = tconn.cursor()
            try:
                cur.execute(stg_ddl_exact if stg_ddl_exact != create_ddl else stg_ddl)
                if hasattr(tconn, "commit"):
                    tconn.commit()
                sql_proofs.append(f"-- 创建高速临时表 {write_table}")
            finally:
                cur.close()

    total_rows = 0
    total_bytes = 0
    done_shards = 0
    failed_shards = 0
    errors: List[str] = []
    pending_shards = [s for s in shards if s.get("status") != "done"]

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
            if on_progress:
                on_progress(rc, rc * 64, 0)
            if on_shard_update:
                on_shard_update(
                    {
                        **sh,
                        "status": "done",
                        "rows_done": rc,
                        "bytes_done": rc * 64,
                        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
                    }
                )
        except Exception as exc:
            failed_shards += 1
            errors.append(str(exc))
            if on_shard_update:
                on_shard_update({**sh, "status": "failed", "error_msg": str(exc)})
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
            }
    else:
        # 3. 读写解耦有界背压管道（支持多片并行或单流扇出多写）
        eff_readers = max(1, min(int(perf_cfg.get("reader_concurrency") or 2), max(1, len(pending_shards))))
        eff_writers = max(1, min(int(perf_cfg.get("writer_concurrency") or 4), tgt_adapter.max_writer_concurrency))
        stats_lock = threading.Lock()
        in_flight_bytes = [0]

        def _process_single_shard(sh: Dict[str, Any]) -> None:
            nonlocal total_rows, total_bytes, done_shards, failed_shards
            if cancel_token.pause_requested or cancel_token.abort_requested:
                return
            t0 = time.perf_counter()
            pred = str(sh.get("predicate_sql") or "")
            sel_sql = src_adapter.build_select_sql(src_schema, src_table, select_exprs, pred)
            with stats_lock:
                if len(sql_proofs) < 6:
                    sql_proofs.append(sel_sql)
            if on_shard_update:
                on_shard_update({**sh, "status": "running", "rows_done": 0, "bytes_done": 0})

            # 若仅 1 个分片且目标支持多并发写，则该分片采用 1-to-N 扇出队列并行写
            fanout_writers = eff_writers if len(pending_shards) == 1 else max(1, eff_writers // eff_readers)
            fanout_writers = min(fanout_writers, tgt_adapter.max_writer_concurrency)
            chunk_q: "queue.Queue[Optional[Tuple[List[List[Any]], int]]]" = queue.Queue(maxsize=max_queue_items)
            writer_err: List[BaseException] = []
            shard_rows = [0]
            shard_bytes = [0]

            def _writer_worker() -> None:
                try:
                    with open_writable_conn(ctx, tgt_conn_id, timeout_sec=300) as wconn:
                        whkey = cancel_token.register_handle(wconn, tgt_adapter.dialect_name)
                        try:
                            while True:
                                item = chunk_q.get()
                                try:
                                    if item is None:
                                        return
                                    batch_rows, b_size = item
                                    if cancel_token.abort_requested:
                                        raise JobAbortedError("任务已强行中止")
                                    if lag_limit_ms > 0:
                                        lag = probe_replication_lag_ms(wconn, tgt_adapter.dialect_name)
                                        if lag is not None and lag > lag_limit_ms:
                                            time.sleep(min(2.0, lag / 1000.0))
                                    written = tgt_adapter.write_batch(
                                        wconn,
                                        tgt_schema,
                                        write_table,
                                        target_cols,
                                        batch_rows,
                                        profile=tgt_prof,
                                    )
                                    with stats_lock:
                                        shard_rows[0] += written
                                        shard_bytes[0] += b_size
                                        in_flight_bytes[0] = max(0, in_flight_bytes[0] - b_size)
                                    if on_progress:
                                        on_progress(written, b_size, in_flight_bytes[0])
                                finally:
                                    chunk_q.task_done()
                        finally:
                            cancel_token.unregister_handle(whkey)
                except BaseException as exc:
                    writer_err.append(exc)

            w_threads = [threading.Thread(target=_writer_worker, daemon=True) for _ in range(fanout_writers)]
            for wt in w_threads:
                wt.start()

            read_exc: Optional[BaseException] = None
            try:
                with open_readonly_conn(ctx, src_conn_id, timeout_sec=300) as rconn:
                    rhkey = cancel_token.register_handle(rconn, src_adapter.dialect_name)
                    try:
                        for raw_batch in src_adapter.iter_read_batches(rconn, sel_sql, batch_size, cancel_token):
                            if writer_err:
                                raise writer_err[0]
                            if cancel_token.abort_requested:
                                raise JobAbortedError("任务已强行中止")
                            if row_transformer is not None:
                                out_batch = [row_transformer(r) for r in raw_batch]
                            else:
                                out_batch = raw_batch
                            b_size = estimate_batch_bytes(out_batch)
                            # 字节配额背压控制（永不 OOM）
                            while in_flight_bytes[0] > mem_budget_bytes and not cancel_token.abort_requested and not writer_err:
                                time.sleep(0.02)
                            with stats_lock:
                                in_flight_bytes[0] += b_size
                            chunk_q.put((out_batch, b_size))
                    finally:
                        cancel_token.unregister_handle(rhkey)
            except BaseException as exc:
                read_exc = exc
            finally:
                for _ in range(fanout_writers):
                    try:
                        chunk_q.put(None, timeout=2.0)
                    except Exception:
                        pass
                for wt in w_threads:
                    wt.join(timeout=15.0)

            final_err = read_exc or (writer_err[0] if writer_err else None)
            elapsed_ms = int((time.perf_counter() - t0) * 1000)
            if final_err is not None:
                is_abort = isinstance(final_err, JobAbortedError) or cancel_token.abort_requested
                with stats_lock:
                    if not is_abort:
                        failed_shards += 1
                        errors.append(f"{sh.get('label')}: {final_err}")
                if on_shard_update:
                    on_shard_update(
                        {
                            **sh,
                            "status": "pending" if is_abort else "failed",
                            "rows_done": 0 if is_abort else shard_rows[0],
                            "bytes_done": 0 if is_abort else shard_bytes[0],
                            "elapsed_ms": elapsed_ms,
                            "error_msg": "" if is_abort else str(final_err),
                        }
                    )
                return

            with stats_lock:
                total_rows += shard_rows[0]
                total_bytes += shard_bytes[0]
                done_shards += 1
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

        with concurrent.futures.ThreadPoolExecutor(max_workers=eff_readers) as pool:
            futs = [pool.submit(_process_single_shard, sh) for sh in pending_shards]
            for f in futs:
                f.result()

    # 4. 若为 STAGE_UPSERT，全部切片落齐后执行服务端单句 MERGE 并清理临时表
    if use_staging:
        try:
            if failed_shards == 0 and not cancel_token.abort_requested and not cancel_token.pause_requested:
                with open_writable_conn(ctx, tgt_conn_id, timeout_sec=300) as mconn:
                    merge_sql = tgt_adapter.merge_staging_to_target(
                        mconn,
                        schema_name=tgt_schema,
                        staging_table=write_table,
                        target_table=tgt_table,
                        target_cols=target_cols,
                        key_cols=key_cols,
                    )
                    sql_proofs.append(merge_sql)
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
    }
