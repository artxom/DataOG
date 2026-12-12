"""华为 GaussDB(DWS) / PostgreSQL / openGauss / Kingbase 协议适配器：COPY FROM STDIN 高速批量写 + ON CONFLICT/MERGE (engines/pg_dws.py)."""

from __future__ import annotations

import csv
import io
from typing import Any, Iterator, List, Sequence

from ..type_mapper import qualify_table, quote_ident
from .base import BaseProtocolAdapter, CancelToken, JobAbortedError


class PgDwsAdapter(BaseProtocolAdapter):
    dialect_name = "PGSQL"
    max_writer_concurrency = 16
    supports_native_copy_pipe = True

    def __init__(self, dialect_name: str = "PGSQL") -> None:
        self.dialect_name = dialect_name

    def iter_read_batches(
        self,
        raw_conn: Any,
        select_sql: str,
        batch_size: int,
        cancel_token: CancelToken,
    ) -> Iterator[List[List[Any]]]:
        """优先使用服务端命名游标流式拉取（避免把千万行结果一次性缓冲到 libpq 客户端内存）."""
        try:
            cur = raw_conn.cursor(name=f"dog_mig_{id(raw_conn) & 0xFFFF}")
            cur.itersize = batch_size
        except Exception:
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
                buf = io.StringIO()
                writer = csv.writer(buf, lineterminator="\n")
                for r in rows:
                    writer.writerow([r"\N" if v is None else str(v) for v in r])
                buf.seek(0)
                copy_sql = f"COPY {fq} ({cols_sql}) FROM STDIN WITH (FORMAT csv, NULL '\\N')"
                cur.copy_expert(copy_sql, buf)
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
        # 华为 DWS 兼容 ANSI MERGE INTO，PGSQL 优先 ON CONFLICT DO UPDATE
        if self.dialect_name == "DWS":
            return super().merge_staging_to_target(
                raw_conn,
                schema_name=schema_name,
                staging_table=staging_table,
                target_table=target_table,
                target_cols=target_cols,
                key_cols=key_cols,
            )
        fq_stg = qualify_table(schema_name, staging_table, self.dialect_name)
        fq_tgt = qualify_table(schema_name, target_table, self.dialect_name)
        keys = [k for k in key_cols if k in target_cols]
        if not keys:
            raise ValueError("主键合并模式必须至少指定 1 个主键列")
        non_keys = [c for c in target_cols if c not in keys]
        cols_csv = ", ".join(quote_ident(c, self.dialect_name) for c in target_cols)
        keys_csv = ", ".join(quote_ident(k, self.dialect_name) for k in keys)
        if non_keys:
            updates = ", ".join(
                f"{quote_ident(c, self.dialect_name)} = EXCLUDED.{quote_ident(c, self.dialect_name)}" for c in non_keys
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
        try:
            cur.execute(sql)
            raw_conn.commit()
        finally:
            cur.close()
        return sql
