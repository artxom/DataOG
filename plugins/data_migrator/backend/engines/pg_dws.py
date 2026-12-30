"""华为 GaussDB(DWS) / PostgreSQL / openGauss / Kingbase 协议适配器：
- 内置兜底也支持真正的 `COPY (...) TO STDOUT` -> 多 MB 有界块扇出 -> 并发 `COPY ... FROM STDIN` 零解析直通；
- `STAGE_UPSERT` 兼容 DWS `MERGE INTO` 与 PG `ON CONFLICT DO UPDATE` (engines/pg_dws.py).
"""

from __future__ import annotations

import csv
import io
import queue
import threading
import time
from typing import Any, Callable, Iterator, List, Optional, Sequence, Tuple

from ..db_session import (
    open_readonly_conn,
    open_writable_conn,
    snapshot_pg_cancel_handle,
)
from ..type_mapper import qualify_table, quote_ident
from .base import BaseProtocolAdapter, CancelToken, JobAbortedError, _tag_exc, resolve_target_key_cols


_COPY_EXPERT_BUF_SIZE = 2 * 1024 * 1024  # 2 MB（psycopg2 默认仅 8 KB，显著减少 GIL 与内核态往返）


def _copy_expert_buffered(cur: Any, sql: str, file_obj: Any) -> None:
    try:
        cur.copy_expert(sql, file_obj, size=_COPY_EXPERT_BUF_SIZE)
    except TypeError as exc:
        if "size" in str(exc):
            cur.copy_expert(sql, file_obj)
        else:
            raise


class CopyPipeUnsupportedError(RuntimeError):
    """仅当源端尚未推送任何数据时 COPY TO STDOUT 语法/权限不支持才触发，允许安全降级至游标读取."""

    _fallback_to_cursor = True


class _SiblingWriterFailedError(RuntimeError):
    """同分片其它写入线程已报错时，立刻通过 CopyFail 中断本线程 COPY FROM STDIN 并干净回滚."""


class _SourceReaderFailedError(RuntimeError):
    """源端读取线程异常中断时，立刻通过 CopyFail 撤销在途未提交 COPY 事务，严禁部分提交污染目标表."""


def _ensure_standard_conforming_strings(conn: Any, cur: Any) -> None:
    """在华为 DWS ORA/TD 兼容库上确保 NULL '\\N' 始终按字面量解析."""
    if not hasattr(cur, "execute"):
        return
    try:
        cur.execute("SET standard_conforming_strings = on")
    except Exception:
        try:
            if hasattr(conn, "rollback"):
                conn.rollback()
        except Exception:
            pass


def _is_copy_syntax_error(exc: BaseException) -> bool:
    low = str(exc or "").lower()
    return "42601" in low or "syntax error" in low


def _format_pg_csv_cell(v: Any) -> str:
    """将单格编码为 PostgreSQL COPY (FORMAT csv, NULL '\\N')，精确区分 SQL NULL 与字面字符串 '\\N'."""
    if v is None:
        return r"\N"
    if isinstance(v, (bytes, bytearray, memoryview)):
        raw_b = bytes(v)
        return ("\\x" + raw_b.hex()) if raw_b else ""
    s = str(v)
    if s == r"\N" or "," in s or '"' in s or "\n" in s or "\r" in s:
        return '"' + s.replace('"', '""') + '"'
    return s


class _QuoteAwareCsvPipeSink:
    """将 psycopg2 COPY TO STDOUT 推送的原始 CSV 字节流按完整未加引号换行切分为多 MB 块，零反序列化开销。
    支持首段渐进预热小块（warmup_bytes / warmup_chunks），让 8 万行级中表也能在 <200ms 内拉起多路并行写与实时遥测。
    """

    def __init__(
        self,
        *,
        target_chunk_bytes: int,
        on_chunk: Callable[[bytes, int], None],
        cancel_token: CancelToken,
        warmup_bytes: int = 0,
        warmup_chunks: int = 0,
        on_raw_read: Optional[Callable[[int], None]] = None,
    ) -> None:
        self._target_bytes = max(256 * 1024, int(target_chunk_bytes))
        self._warmup_bytes = (
            max(64 * 1024, min(self._target_bytes, int(warmup_bytes))) if warmup_bytes > 0 else self._target_bytes
        )
        self._warmup_remaining = max(0, int(warmup_chunks)) if warmup_bytes > 0 else 0
        self._on_chunk = on_chunk
        self._on_raw_read = on_raw_read
        self._cancel = cancel_token
        self._buf = bytearray()
        self._rows = 0
        self._in_quotes = False
        self._raw_pending_cb = 0
        self.emitted_chunks = 0

    def _current_threshold(self) -> int:
        return self._warmup_bytes if self._warmup_remaining > 0 else self._target_bytes

    def _consume_warmup_slot(self) -> None:
        if self._warmup_remaining > 0:
            self._warmup_remaining -= 1

    def write(self, data: Any) -> int:
        if self._cancel.abort_requested:
            raise JobAbortedError("任务已强行中止")
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        if not raw:
            return 0
        if self._on_raw_read is not None:
            self._raw_pending_cb += len(raw)
            if self._raw_pending_cb >= 256 * 1024:
                self._on_raw_read(self._raw_pending_cb)
                self._raw_pending_cb = 0
        # 快速路径：进入本批前不在引号内且本批不含 '"'，则本批内所有 '\n' 均 100% 保证在引号外。
        # 严禁向历史 self._buf 中做 rfind('\n')，避免误切进历史跨行引号字段！
        if not self._in_quotes and b'"' not in raw:
            old_len = len(self._buf)
            self._buf.extend(raw)
            self._rows += raw.count(b"\n")
            if len(self._buf) >= self._current_threshold():
                raw_cut = raw.rfind(b"\n")
                if raw_cut >= 0:
                    cut = old_len + raw_cut
                    head = bytes(self._buf[: cut + 1])
                    tail = self._buf[cut + 1 :]
                    tail_nl = tail.count(b"\n")
                    emit_rows = max(1, self._rows - tail_nl)
                    self._buf = bytearray(tail)
                    self._rows = tail_nl
                    self.emitted_chunks += 1
                    self._consume_warmup_slot()
                    self._on_chunk(head, emit_rows)
            return len(raw)

        # 含双引号或跨行引号字段时的精确 RFC-4180 扫描
        start = 0
        for idx, b in enumerate(raw):
            if b == 34:  # '"'
                self._in_quotes = not self._in_quotes
            elif b == 10 and not self._in_quotes:  # '\n'
                self._rows += 1
                if len(self._buf) + (idx + 1 - start) >= self._current_threshold():
                    self._buf.extend(raw[start : idx + 1])
                    chunk = bytes(self._buf)
                    rows = self._rows
                    self._buf.clear()
                    self._rows = 0
                    self.emitted_chunks += 1
                    self._consume_warmup_slot()
                    self._on_chunk(chunk, rows)
                    start = idx + 1
        if start < len(raw):
            self._buf.extend(raw[start:])
        return len(raw)

    def flush(self) -> None:
        if self._on_raw_read is not None and self._raw_pending_cb > 0:
            self._on_raw_read(self._raw_pending_cb)
            self._raw_pending_cb = 0
        if self._buf:
            chunk = bytes(self._buf)
            rows = self._rows or (1 if chunk.strip() else 0)
            self._buf.clear()
            self._rows = 0
            if rows > 0:
                self.emitted_chunks += 1
                self._consume_warmup_slot()
                self._on_chunk(chunk, rows)


class _MultiChunkCopyReader:
    """将多个多 MB 字节块无缝拼接成一个文件流喂给单次 psycopg2 copy_expert，减少 DWS 小提交碎片."""

    def __init__(self, chunks: Sequence[bytes]) -> None:
        self._chunks = list(chunks)
        self._idx = 0
        self._pos = 0

    def read(self, size: int = -1) -> bytes:
        if self._idx >= len(self._chunks):
            return b""
        if size is None or size < 0:
            rem = [self._chunks[self._idx][self._pos :]] + self._chunks[self._idx + 1 :]
            self._idx = len(self._chunks)
            self._pos = 0
            return b"".join(rem)
        out = bytearray()
        need = int(size)
        while need > 0 and self._idx < len(self._chunks):
            cur = self._chunks[self._idx]
            avail = len(cur) - self._pos
            take = min(need, avail)
            out.extend(cur[self._pos : self._pos + take])
            self._pos += take
            need -= take
            if self._pos >= len(cur):
                self._idx += 1
                self._pos = 0
        return bytes(out)

    def readline(self, size: int = -1) -> bytes:
        return self.read(size if size and size > 0 else 65536)


class _StreamingCopyCommitReader:
    """直接从有界队列连续流式喂给单次 psycopg2 copy_expert，直至达到 commit_bytes 窗口或 EOF：
    - 收到首个预热小块即刻开启目标 COPY FROM STDIN（彻底消除干等 64–128 MB 攒满再发的延迟）；
    - 按块与 2 MB 帧实时推送已写进度，让内建回退通道在 8 万行表上也丝滑刷新吞吐与行数；
    - 仍保持 64–128 MB 单次大事务提交窗口，对华为 DWS 列存 CU 友好。
    """

    def __init__(
        self,
        *,
        first_item: Tuple[bytes, int],
        chunk_q: "queue.Queue[Optional[Tuple[bytes, int]]]",
        commit_bytes: int,
        cancel_token: CancelToken,
        writer_err: List[BaseException],
        on_chunk_done: Callable[[int, int, int], None],
        on_frame_bytes: Optional[Callable[[int], None]] = None,
        on_abandon_chunk: Optional[Callable[[int], None]] = None,
        read_failed: Optional[threading.Event] = None,
    ) -> None:
        self._chunk_q = chunk_q
        self._commit_bytes = max(256 * 1024, int(commit_bytes))
        self._cancel = cancel_token
        self._writer_err = writer_err
        self._read_failed = read_failed
        self._on_chunk_done = on_chunk_done
        self._on_frame_bytes = on_frame_bytes
        self._on_abandon_chunk = on_abandon_chunk
        self._cur_data: bytes = first_item[0]
        self._cur_rows: int = int(first_item[1])
        self._cur_pos: int = 0
        self._cur_reported_bytes: int = 0
        self._cur_active: bool = True
        self.eof: bool = False
        self.aborted: bool = False
        self.session_rows: int = 0
        self.session_bytes: int = 0

    def _finish_current_chunk(self) -> None:
        if not self._cur_active:
            return
        total_b = len(self._cur_data)
        rem_b = max(0, total_b - self._cur_reported_bytes)
        r_cnt = self._cur_rows
        self._cur_active = False
        self._cur_data = b""
        self._cur_rows = 0
        self._cur_pos = 0
        self._cur_reported_bytes = 0
        self._chunk_q.task_done()
        self.session_rows += r_cnt
        self.session_bytes += total_b
        self._on_chunk_done(r_cnt, rem_b, total_b)

    def release_unfinished(self) -> None:
        if self._cur_active:
            total_b = len(self._cur_data)
            self._cur_active = False
            self._cur_data = b""
            self._cur_rows = 0
            self._cur_pos = 0
            self._cur_reported_bytes = 0
            self._chunk_q.task_done()
            if self._on_abandon_chunk is not None:
                self._on_abandon_chunk(total_b)

    def _check_abort_signals(self) -> None:
        if self._cancel.abort_requested:
            self.aborted = True
            raise JobAbortedError("任务已强行中止")
        if self._writer_err:
            self.aborted = True
            raise _SiblingWriterFailedError("同分片其它写入线程发生异常")
        if self._read_failed is not None and self._read_failed.is_set():
            self.aborted = True
            raise _SourceReaderFailedError("源端读取通道已异常中断")

    def read(self, size: int = -1) -> bytes:
        self._check_abort_signals()
        if self.eof:
            return b""
        need = _COPY_EXPERT_BUF_SIZE if (size is None or size <= 0) else int(size)
        out = bytearray()
        while len(out) < need:
            self._check_abort_signals()

            if not self._cur_active:
                if self.eof or self.session_bytes >= self._commit_bytes:
                    break
                if out:
                    try:
                        nxt = self._chunk_q.get_nowait()
                    except queue.Empty:
                        break
                else:
                    nxt = None
                    while True:
                        self._check_abort_signals()
                        try:
                            nxt = self._chunk_q.get(timeout=0.2)
                            break
                        except queue.Empty:
                            continue
                if nxt is None:
                    self._chunk_q.task_done()
                    self._check_abort_signals()
                    self.eof = True
                    break
                self._cur_data, self._cur_rows = nxt[0], int(nxt[1])
                self._cur_pos = 0
                self._cur_reported_bytes = 0
                self._cur_active = True

            avail = len(self._cur_data) - self._cur_pos
            take = min(need - len(out), avail)
            if take > 0:
                out.extend(self._cur_data[self._cur_pos : self._cur_pos + take])
                self._cur_pos += take
                if self._cur_pos < len(self._cur_data):
                    self._cur_reported_bytes += take
                    if self._on_frame_bytes is not None:
                        self._on_frame_bytes(take)
            if self._cur_pos >= len(self._cur_data):
                self._finish_current_chunk()
        return bytes(out)

    def readline(self, size: int = -1) -> bytes:
        return self.read(size if size and size > 0 else _COPY_EXPERT_BUF_SIZE)


class PgDwsAdapter(BaseProtocolAdapter):
    dialect_name = "PGSQL"
    max_writer_concurrency = 16
    supports_native_copy_pipe = True

    def __init__(self, dialect_name: str = "PGSQL") -> None:
        self.dialect_name = dialect_name

    def build_select_sql(
        self,
        schema_name: str,
        table_name: str,
        select_exprs: Sequence[str],
        predicate_sql: str = "",
        partition_name: str = "",
        table_sample_sql: str = "",
    ) -> str:
        _ = table_sample_sql
        fq = qualify_table(schema_name, table_name, self.dialect_name)
        part_clean = str(partition_name or "").strip()
        part_clause = f" PARTITION ({quote_ident(part_clean, self.dialect_name)})" if part_clean else ""
        cols_sql = ", ".join(select_exprs)
        where = f" WHERE {predicate_sql}" if str(predicate_sql or "").strip() else ""
        return f"SELECT {cols_sql} FROM {fq}{part_clause}{where}"

    def iter_read_batches(
        self,
        raw_conn: Any,
        select_sql: str,
        batch_size: int,
        cancel_token: CancelToken,
    ) -> Iterator[List[List[Any]]]:
        """脱敏/异构场景下的流式游标读取."""
        try:
            cur = raw_conn.cursor(name=f"dog_mig_{id(raw_conn) & 0xFFFF}")
            cur.itersize = max(5000, int(batch_size or 10000))
        except Exception:
            cur = raw_conn.cursor()
        try:
            cur.execute(select_sql)
            while True:
                if cancel_token.abort_requested:
                    raise JobAbortedError("任务已强行中止")
                rows = cur.fetchmany(max(5000, int(batch_size or 10000)))
                if not rows:
                    break
                yield [list(r) for r in rows]
        finally:
            cur.close()

    def stream_copy_pipe_shard(
        self,
        ctx: Any,
        *,
        src_conn_id: str,
        tgt_conn_id: str,
        select_sql: str = "",
        select_sqls: Optional[Sequence[str]] = None,
        tgt_schema: str,
        write_table: str,
        target_cols: Sequence[str],
        fanout_writers: int,
        chunk_bytes: int,
        commit_bytes: int,
        mem_budget_bytes: int,
        cancel_token: CancelToken,
        on_progress: Optional[Callable[[int, int, int], None]] = None,
        on_read_progress: Optional[Callable[[int, int, int], None]] = None,
    ) -> Tuple[int, int]:
        """内置兜底真 COPY TO STDOUT -> 多 MB 有界块队列 -> 并发流式 COPY FROM STDIN 零解析直通（支持分区分组复用单连接）."""
        eff_sqls = [str(s).strip() for s in (select_sqls or ([select_sql] if select_sql else [])) if str(s or "").strip()]
        if not eff_sqls:
            return 0, 0
        fq = qualify_table(tgt_schema, write_table, self.dialect_name)
        cols_sql = ", ".join(quote_ident(c, self.dialect_name) for c in target_cols)
        copy_in_sql = f"COPY {fq} ({cols_sql}) FROM STDIN WITH (FORMAT csv, NULL '\\N')"
        copy_in_legacy_sql = f"COPY {fq} ({cols_sql}) FROM STDIN CSV NULL '\\N'"
        use_legacy_copy_in = [False]
        max_q = max(4, mem_budget_bytes // max(256 * 1024, chunk_bytes))
        chunk_q: "queue.Queue[Optional[Tuple[bytes, int]]]" = queue.Queue(maxsize=max_q)

        stats_lock = threading.Lock()
        in_flight = [0]
        written_rows = [0]
        written_bytes = [0]
        writer_err: List[BaseException] = []
        read_failed_evt = threading.Event()
        src_conn_lock = threading.Lock()
        src_conn_ref: List[Optional[Tuple[Any, Any]]] = [None]

        def _cancel_shard_source() -> None:
            with src_conn_lock:
                entry = src_conn_ref[0]
                src_conn_ref[0] = None
            if entry is not None:
                rc, pg_c = entry
                CancelToken._dispatch_cancel(rc, self.dialect_name, None, pg_c)

        def _writer_worker() -> None:
            next_item: Optional[Tuple[bytes, int]] = None
            item_owned = False
            try:
                while True:
                    if cancel_token.abort_requested:
                        return
                    if writer_err or read_failed_evt.is_set():
                        return
                    try:
                        next_item = chunk_q.get(timeout=0.2)
                        break
                    except queue.Empty:
                        continue
                if next_item is None:
                    chunk_q.task_done()
                    return
                item_owned = True
                if writer_err or read_failed_evt.is_set():
                    with stats_lock:
                        in_flight[0] = max(0, in_flight[0] - len(next_item[0]))
                    chunk_q.task_done()
                    item_owned = False
                    return
                with open_writable_conn(ctx, tgt_conn_id, timeout_sec=300) as wconn:
                    whkey = cancel_token.register_handle(wconn, self.dialect_name)
                    try:
                        cur = wconn.cursor()
                        try:
                            _ensure_standard_conforming_strings(wconn, cur)

                            def _on_chunk_done(r_cnt: int, rem_b: int, total_b: int) -> None:
                                with stats_lock:
                                    in_flight[0] = max(0, in_flight[0] - total_b)
                                    cur_mem = in_flight[0]
                                if on_progress:
                                    on_progress(r_cnt, rem_b, cur_mem)

                            def _on_frame_bytes(frame_b: int) -> None:
                                if on_progress and frame_b > 0:
                                    with stats_lock:
                                        cur_mem = in_flight[0]
                                    on_progress(0, frame_b, cur_mem)

                            def _on_abandon_chunk(total_b: int) -> None:
                                with stats_lock:
                                    in_flight[0] = max(0, in_flight[0] - total_b)

                            while True:
                                if cancel_token.abort_requested:
                                    raise JobAbortedError("任务已强行中止")
                                if writer_err or read_failed_evt.is_set():
                                    return
                                assert next_item is not None
                                reader = _StreamingCopyCommitReader(
                                    first_item=next_item,
                                    chunk_q=chunk_q,
                                    commit_bytes=commit_bytes,
                                    cancel_token=cancel_token,
                                    writer_err=writer_err,
                                    on_chunk_done=_on_chunk_done,
                                    on_frame_bytes=_on_frame_bytes,
                                    on_abandon_chunk=_on_abandon_chunk,
                                    read_failed=read_failed_evt,
                                )
                                item_owned = False  # reader now owns task_done() for next_item
                                try:
                                    eff_sql = copy_in_legacy_sql if use_legacy_copy_in[0] else copy_in_sql
                                    try:
                                        _copy_expert_buffered(cur, eff_sql, reader)
                                    except (_SiblingWriterFailedError, _SourceReaderFailedError):
                                        wconn.rollback()
                                        return
                                    except Exception as copy_in_exc:
                                        if reader.aborted:
                                            wconn.rollback()
                                            if cancel_token.abort_requested:
                                                raise JobAbortedError("任务已强行中止") from copy_in_exc
                                            if writer_err or read_failed_evt.is_set():
                                                return
                                            raise
                                        if (
                                            not use_legacy_copy_in[0]
                                            and reader.session_bytes == 0
                                            and reader._cur_pos == 0
                                            and _is_copy_syntax_error(copy_in_exc)
                                        ):
                                            wconn.rollback()
                                            _ensure_standard_conforming_strings(wconn, cur)
                                            use_legacy_copy_in[0] = True
                                            _copy_expert_buffered(cur, copy_in_legacy_sql, reader)
                                        else:
                                            raise
                                    if (
                                        reader.aborted
                                        or cancel_token.abort_requested
                                        or writer_err
                                        or read_failed_evt.is_set()
                                    ):
                                        wconn.rollback()
                                        if cancel_token.abort_requested:
                                            raise JobAbortedError("任务已强行中止")
                                        return
                                    wconn.commit()
                                    with stats_lock:
                                        written_rows[0] += reader.session_rows
                                        written_bytes[0] += reader.session_bytes
                                finally:
                                    reader.release_unfinished()

                                if reader.eof:
                                    return
                                while True:
                                    if cancel_token.abort_requested:
                                        raise JobAbortedError("任务已强行中止")
                                    if writer_err or read_failed_evt.is_set():
                                        return
                                    try:
                                        nxt = chunk_q.get(timeout=0.2)
                                        break
                                    except queue.Empty:
                                        continue
                                if nxt is None:
                                    chunk_q.task_done()
                                    return
                                next_item = nxt
                                item_owned = True
                        except (_SiblingWriterFailedError, _SourceReaderFailedError):
                            try:
                                wconn.rollback()
                            except Exception:
                                pass
                            return
                        except BaseException:
                            try:
                                wconn.rollback()
                            except Exception:
                                pass
                            raise
                        finally:
                            cur.close()
                    finally:
                        cancel_token.unregister_handle(whkey)
            except (_SiblingWriterFailedError, _SourceReaderFailedError):
                return
            except BaseException as exc:
                writer_err.append(exc)
                _cancel_shard_source()
            finally:
                if item_owned and next_item is not None:
                    with stats_lock:
                        in_flight[0] = max(0, in_flight[0] - len(next_item[0]))
                    chunk_q.task_done()

        w_threads = [threading.Thread(target=_writer_worker, daemon=True) for _ in range(max(1, fanout_writers))]
        for wt in w_threads:
            wt.start()

        read_exc: Optional[BaseException] = None
        sink_emitted = [0]
        try:
            with open_readonly_conn(ctx, src_conn_id, timeout_sec=300) as rconn:
                rhkey = cancel_token.register_handle(rconn, self.dialect_name)
                src_pg_cancel = snapshot_pg_cancel_handle(rconn, self.dialect_name)
                with src_conn_lock:
                    src_conn_ref[0] = (rconn, src_pg_cancel)
                try:
                    cur = rconn.cursor()
                    try:
                        if not hasattr(cur, "copy_expert"):
                            raise CopyPipeUnsupportedError("当前驱动不支持 copy_expert")
                        _ensure_standard_conforming_strings(rconn, cur)

                        def _on_raw_read(nbytes: int) -> None:
                            if on_read_progress and nbytes > 0:
                                with stats_lock:
                                    cur_mem = in_flight[0]
                                on_read_progress(0, nbytes, cur_mem)

                        def _emit_chunk(data: bytes, rows: int) -> None:
                            sink_emitted[0] += 1
                            if writer_err:
                                raise writer_err[0]
                            while in_flight[0] > mem_budget_bytes and not cancel_token.abort_requested and not writer_err:
                                time.sleep(0.015)
                            if cancel_token.abort_requested:
                                raise JobAbortedError("任务已强行中止")
                            if writer_err:
                                raise writer_err[0]
                            with stats_lock:
                                in_flight[0] += len(data)
                                cur_mem = in_flight[0]
                            if on_read_progress:
                                on_read_progress(rows, 0, cur_mem)
                            while True:
                                if writer_err:
                                    with stats_lock:
                                        in_flight[0] = max(0, in_flight[0] - len(data))
                                    raise writer_err[0]
                                if cancel_token.abort_requested:
                                    with stats_lock:
                                        in_flight[0] = max(0, in_flight[0] - len(data))
                                    raise JobAbortedError("任务已强行中止")
                                try:
                                    chunk_q.put((data, rows), timeout=0.2)
                                    break
                                except queue.Full:
                                    continue

                        warmup_bytes = max(256 * 1024, min(1024 * 1024, chunk_bytes // 8))
                        warmup_chunks = min(32, fanout_writers * 2) if fanout_writers > 1 else 2
                        sink = _QuoteAwareCsvPipeSink(
                            target_chunk_bytes=chunk_bytes,
                            on_chunk=_emit_chunk,
                            cancel_token=cancel_token,
                            warmup_bytes=warmup_bytes,
                            warmup_chunks=warmup_chunks,
                            on_raw_read=_on_raw_read,
                        )
                        try:
                            for cur_sql in eff_sqls:
                                if cancel_token.abort_requested:
                                    raise JobAbortedError("任务已强行中止")
                                copy_out_variants = (
                                    f"COPY ({cur_sql}) TO STDOUT WITH (FORMAT csv, NULL '\\N')",
                                    f"COPY ({cur_sql}) TO STDOUT CSV NULL '\\N'",
                                )
                                for idx_v, copy_out_sql in enumerate(copy_out_variants):
                                    try:
                                        _copy_expert_buffered(cur, copy_out_sql, sink)
                                        break
                                    except (JobAbortedError, CopyPipeUnsupportedError):
                                        raise
                                    except Exception as copy_exc:
                                        if idx_v == 0 and sink_emitted[0] == 0 and not writer_err and _is_copy_syntax_error(copy_exc):
                                            try:
                                                if hasattr(rconn, "rollback"):
                                                    rconn.rollback()
                                            except Exception:
                                                pass
                                            continue
                                        if sink_emitted[0] == 0 and not writer_err:
                                            raise CopyPipeUnsupportedError(str(copy_exc)) from copy_exc
                                        raise
                            sink.flush()
                        except (JobAbortedError, CopyPipeUnsupportedError):
                            raise
                    finally:
                        cur.close()
                finally:
                    with src_conn_lock:
                        leftover = src_conn_ref[0]
                        src_conn_ref[0] = None
                    if leftover is not None and leftover[1] is not None:
                        leftover[1].release()
                    cancel_token.unregister_handle(rhkey)
        except BaseException as exc:
            read_exc = exc
            read_failed_evt.set()
        finally:
            def _drain_pending_chunks() -> None:
                while True:
                    try:
                        dropped = chunk_q.get_nowait()
                        if dropped is not None:
                            with stats_lock:
                                in_flight[0] = max(0, in_flight[0] - len(dropped[0]))
                        chunk_q.task_done()
                    except queue.Empty:
                        break

            def _send_abort_wakeups() -> None:
                for _ in range(len(w_threads)):
                    if not any(wt.is_alive() for wt in w_threads):
                        break
                    try:
                        chunk_q.put_nowait(None)
                    except queue.Full:
                        break

            aborted_or_err = bool(writer_err or read_exc is not None or cancel_token.abort_requested)
            if aborted_or_err:
                _drain_pending_chunks()
                _send_abort_wakeups()
            else:
                # 正常读完：可靠投递与写入线程数等量的 EOF 哨兵，绝不因队列暂满而丢哨兵导致挂起
                sentinels = 0
                while sentinels < len(w_threads) and any(wt.is_alive() for wt in w_threads):
                    if writer_err or cancel_token.abort_requested:
                        aborted_or_err = True
                        _drain_pending_chunks()
                        _send_abort_wakeups()
                        break
                    try:
                        chunk_q.put(None, timeout=0.2)
                        sentinels += 1
                    except queue.Full:
                        continue

            if not aborted_or_err:
                # 正常收尾：持续等待所有写入线程完成 DWS 大事务 COMMIT，绝不因固定 20s 超时而静默丢行
                while any(wt.is_alive() for wt in w_threads):
                    if cancel_token.abort_requested or writer_err:
                        aborted_or_err = True
                        _drain_pending_chunks()
                        _send_abort_wakeups()
                        break
                    for wt in w_threads:
                        if wt.is_alive():
                            wt.join(timeout=0.5)

            if any(wt.is_alive() for wt in w_threads):
                # 仅在强制中止或异常后使用有界总宽限超时（20s）等待回滚退出
                deadline = time.monotonic() + 20.0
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
            # 优先暴露根因目标端写入错误，不被读取端因写失败引发的次生报错掩盖
            final_err = (writer_err[0] if writer_err else None) or read_exc
            if final_err is None and any(wt.is_alive() for wt in w_threads):
                final_err = RuntimeError("目标写入线程未能正常退出，已阻断不完整提交")
        if final_err is not None:
            raise final_err
        return written_rows[0], written_bytes[0]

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
        """优先走 psycopg2 C 级 COPY ... FROM STDIN (FORMAT csv)，不可用时优雅回退批量 INSERT."""
        if not rows:
            return 0
        fq = qualify_table(schema_name, table_name, self.dialect_name)
        cols_sql = ", ".join(quote_ident(c, self.dialect_name) for c in target_cols)
        cur = raw_conn.cursor()
        try:
            if hasattr(cur, "copy_expert"):
                payload_txt = "\n".join(",".join(_format_pg_csv_cell(v) for v in r) for r in rows) + "\n"
                buf = io.StringIO(payload_txt)
                copy_sql = f"COPY {fq} ({cols_sql}) FROM STDIN WITH (FORMAT csv, NULL '\\N')"
                try:
                    _copy_expert_buffered(cur, copy_sql, buf)
                except Exception as copy_exc:
                    if _is_copy_syntax_error(copy_exc):
                        raw_conn.rollback()
                        buf.seek(0)
                        _copy_expert_buffered(cur, f"COPY {fq} ({cols_sql}) FROM STDIN CSV NULL '\\N'", buf)
                    else:
                        raise
                raw_conn.commit()
                return len(rows)
            placeholders = ", ".join(["%s"] * len(target_cols))
            cur.executemany(f"INSERT INTO {fq} ({cols_sql}) VALUES ({placeholders})", rows)
            raw_conn.commit()
            return len(rows)
        except BaseException:
            try:
                raw_conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cur.close()

    @staticmethod
    def _is_missing_conflict_constraint_error(exc: BaseException) -> bool:
        pgcode = str(getattr(exc, "pgcode", "") or "").strip().upper()
        if pgcode == "42P10":
            return True
        low = str(exc or "").lower()
        return "42p10" in low or "no unique or exclusion constraint matching the on conflict" in low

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
        # 华为 DWS 兼容 ANSI MERGE INTO（原生支持任意逻辑业务键）
        if self.dialect_name == "DWS":
            return super().merge_staging_to_target(
                raw_conn,
                schema_name=schema_name,
                staging_table=staging_table,
                target_table=target_table,
                target_cols=target_cols,
                key_cols=key_cols,
                conflict_mode=conflict_mode,
                has_physical_unique_key=has_physical_unique_key,
            )
        dt = self.dialect_name
        fq_stg = qualify_table(schema_name, staging_table, dt)
        fq_tgt = qualify_table(schema_name, target_table, dt)
        keys = resolve_target_key_cols(key_cols, target_cols)
        if not keys:
            raise ValueError("主键合并模式必须至少指定 1 个主键列")
        cmode = "skip" if str(conflict_mode or "update").strip().lower() == "skip" else "update"
        key_lowers = {k.lower() for k in keys}
        non_keys = [c for c in target_cols if c.lower() not in key_lowers]
        cols_csv = ", ".join(quote_ident(c, dt) for c in target_cols)
        keys_csv = ", ".join(quote_ident(k, dt) for k in keys)

        def _exec_logical_merge() -> str:
            on_clause = " AND ".join(f"t.{quote_ident(k, dt)} = s.{quote_ident(k, dt)}" for k in keys)
            dedup_src = f"(SELECT DISTINCT ON ({keys_csv}) {cols_csv} FROM {fq_stg}) AS s"
            ins_sql = (
                f"INSERT INTO {fq_tgt} ({cols_csv}) SELECT {cols_csv} FROM {dedup_src} "
                f"WHERE NOT EXISTS (SELECT 1 FROM {fq_tgt} AS t WHERE {on_clause})"
            )
            stmts: List[str] = []
            if cmode == "update" and non_keys:
                set_clause = ", ".join(f"{quote_ident(c, dt)} = s.{quote_ident(c, dt)}" for c in non_keys)
                stmts.append(f"UPDATE {fq_tgt} AS t SET {set_clause} FROM {dedup_src} WHERE {on_clause}")
            stmts.append(ins_sql)
            cur = raw_conn.cursor()
            cur_sql = ""
            try:
                for st in stmts:
                    cur_sql = st
                    cur.execute(st)
                raw_conn.commit()
            except BaseException as exc:
                _tag_exc(exc, stage="merge", sql=cur_sql)
                try:
                    raw_conn.rollback()
                except Exception:
                    pass
                raise
            finally:
                cur.close()
            return ";\n".join(stmts)

        if has_physical_unique_key is True:
            if cmode == "update" and non_keys:
                updates = ", ".join(
                    f"{quote_ident(c, dt)} = EXCLUDED.{quote_ident(c, dt)}" for c in non_keys
                )
                sql = (
                    f"INSERT INTO {fq_tgt} ({cols_csv}) SELECT {cols_csv} FROM {fq_stg} "
                    f"ON CONFLICT ({keys_csv}) DO UPDATE SET {updates}"
                )
            else:
                sql = (
                    f"INSERT INTO {fq_tgt} ({cols_csv}) SELECT {cols_csv} FROM {fq_stg} "
                    f"ON CONFLICT ({keys_csv}) DO NOTHING"
                )
            cur = raw_conn.cursor()
            fallback_logical = False
            try:
                cur.execute(sql)
                raw_conn.commit()
                return sql
            except BaseException as exc:
                try:
                    raw_conn.rollback()
                except Exception:
                    pass
                if self._is_missing_conflict_constraint_error(exc):
                    fallback_logical = True
                else:
                    _tag_exc(exc, stage="merge", sql=sql)
                    raise
            finally:
                cur.close()
            if fallback_logical:
                return _exec_logical_merge()

        return _exec_logical_merge()
