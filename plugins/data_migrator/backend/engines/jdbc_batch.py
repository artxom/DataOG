"""达梦 DM8 / Oracle / IBM DB2 / 自定义 JDBC 增强协议适配器：直连 raw_jdbc_conn (fetchSize + executeBatch + cancel) (engines/jdbc_batch.py)."""

from __future__ import annotations

from typing import Any, Iterator, List, Sequence

from ..type_mapper import qualify_table, quote_ident
from .base import BaseProtocolAdapter, CancelToken, JobAbortedError


class JdbcBatchAdapter(BaseProtocolAdapter):
    dialect_name = "JDBC"
    max_writer_concurrency = 8

    def __init__(self, dialect_name: str = "DM8") -> None:
        self.dialect_name = dialect_name

    def iter_read_batches(
        self,
        raw_conn: Any,
        select_sql: str,
        batch_size: int,
        cancel_token: CancelToken,
    ) -> Iterator[List[List[Any]]]:
        """优先直调 Java Statement.setFetchSize(batch_size) 流式读取，并支持线程安全 Statement.cancel()."""
        jconn = getattr(raw_conn, "raw_jdbc_conn", None)
        if jconn is None:
            yield from super().iter_read_batches(raw_conn, select_sql, batch_size, cancel_token)
            return

        stmt = jconn.createStatement()
        hkey = cancel_token.register_handle(raw_conn, self.dialect_name, stmt=stmt)
        rs = None
        try:
            try:
                stmt.setFetchSize(max(500, min(10000, int(batch_size))))
            except Exception:
                pass
            rs = stmt.executeQuery(select_sql)
            col_cnt = int(rs.getMetaData().getColumnCount())
            buf: List[List[Any]] = []
            while rs.next():
                if cancel_token.abort_requested:
                    raise JobAbortedError("任务已强行中止")
                row = []
                for idx in range(1, col_cnt + 1):
                    v = rs.getObject(idx)
                    if v is None or rs.wasNull():
                        row.append(None)
                    elif isinstance(v, (bool, int, float, str)):
                        row.append(v)
                    else:
                        row.append(str(v))
                buf.append(row)
                if len(buf) >= batch_size:
                    yield buf
                    buf = []
            if buf:
                yield buf
        finally:
            cancel_token.unregister_handle(hkey)
            if rs is not None:
                try:
                    rs.close()
                except Exception:
                    pass
            try:
                stmt.close()
            except Exception:
                pass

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
        """直调 JDBC PreparedStatement.addBatch() / executeBatch() 批量提交（彻底消除单行 RTT）."""
        if not rows:
            return 0
        fq = qualify_table(schema_name, table_name, self.dialect_name)
        cols_sql = ", ".join(quote_ident(c, self.dialect_name) for c in target_cols)
        qmarks = ", ".join(["?"] * len(target_cols))
        sql = f"INSERT INTO {fq} ({cols_sql}) VALUES ({qmarks})"

        jconn = getattr(raw_conn, "raw_jdbc_conn", None)
        if jconn is None:
            return super().write_batch(raw_conn, schema_name, table_name, target_cols, rows, profile=profile)

        orig_auto = True
        try:
            orig_auto = bool(jconn.getAutoCommit())
            if orig_auto:
                jconn.setAutoCommit(False)
        except Exception:
            pass

        pstmt = jconn.prepareStatement(sql)
        try:
            for r in rows:
                for idx, val in enumerate(r, start=1):
                    pstmt.setObject(idx, val)
                pstmt.addBatch()
            pstmt.executeBatch()
            jconn.commit()
            return len(rows)
        except BaseException:
            try:
                jconn.rollback()
            except Exception:
                pass
            raise
        finally:
            try:
                pstmt.close()
            except Exception:
                pass
            try:
                if orig_auto:
                    jconn.setAutoCommit(True)
            except Exception:
                pass
