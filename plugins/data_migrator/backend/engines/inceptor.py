"""星环 Inceptor / ArgoDB / Hive 协议适配器：分区切片读 + 批量 VALUES 写入 (engines/inceptor.py)."""

from __future__ import annotations

from typing import Any, Iterator, List, Sequence

from ..type_mapper import qualify_table, quote_ident
from .base import BaseProtocolAdapter, CancelToken, JobAbortedError


def _sql_literal(v: Any) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, (int, float)):
        return str(v)
    return "'" + str(v).replace("'", "''") + "'"


class InceptorAdapter(BaseProtocolAdapter):
    dialect_name = "INCEPTOR"
    max_writer_concurrency = 4

    def iter_read_batches(
        self,
        raw_conn: Any,
        select_sql: str,
        batch_size: int,
        cancel_token: CancelToken,
    ) -> Iterator[List[List[Any]]]:
        if hasattr(raw_conn, "execute_query_with_meta"):
            _cols, raw_rows, _trunc = raw_conn.execute_query_with_meta(select_sql, max_rows=5_000_000)
            for i in range(0, len(raw_rows), batch_size):
                if cancel_token.abort_requested:
                    raise JobAbortedError("任务已强行中止")
                yield [list(r) for r in raw_rows[i : i + batch_size]]
            return
        yield from super().iter_read_batches(raw_conn, select_sql, batch_size, cancel_token)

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
        fq = qualify_table(schema_name, table_name, "INCEPTOR")
        cols_sql = ", ".join(quote_ident(c, "INCEPTOR") for c in target_cols)
        sub_chunk = 200
        for i in range(0, len(rows), sub_chunk):
            part = rows[i : i + sub_chunk]
            vals = ", ".join("(" + ", ".join(_sql_literal(v) for v in r) + ")" for r in part)
            sql = f"INSERT INTO {fq} ({cols_sql}) VALUES {vals}"
            if hasattr(raw_conn, "execute_statement"):
                raw_conn.execute_statement(sql)
            else:
                cur = raw_conn.cursor()
                try:
                    cur.execute(sql)
                finally:
                    cur.close()
        return len(rows)
