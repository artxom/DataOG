"""MySQL / OceanBase / TiDB / GBase 协议适配器：SSCursor 无缓冲流式读 + 多行动态封包批量写 + ON DUPLICATE KEY (engines/mysql_family.py)."""

from __future__ import annotations

from typing import Any, Iterator, List, Sequence

from ..type_mapper import qualify_table, quote_ident
from .base import BaseProtocolAdapter, CancelToken, JobAbortedError, _tag_exc, resolve_target_key_cols


class MysqlFamilyAdapter(BaseProtocolAdapter):
    dialect_name = "MYSQL"
    max_writer_concurrency = 12

    def __init__(self, dialect_name: str = "MYSQL") -> None:
        self.dialect_name = dialect_name

    def iter_read_batches(
        self,
        raw_conn: Any,
        select_sql: str,
        batch_size: int,
        cancel_token: CancelToken,
    ) -> Iterator[List[List[Any]]]:
        """优先启用 PyMySQL SSCursor 服务端无缓冲流式游标，内存恒定 O(batch_size)."""
        cur = None
        try:
            import pymysql.cursors  # type: ignore

            cur = raw_conn.cursor(pymysql.cursors.SSCursor)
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
        """按 1000 行子包拼接多行 VALUES 批量插入（单次 RTT 写入千行，避免 PyMySQL 逐行执行）."""
        if not rows:
            return 0
        fq = qualify_table(schema_name, table_name, self.dialect_name)
        cols_sql = ", ".join(quote_ident(c, self.dialect_name) for c in target_cols)
        row_tpl = "(" + ", ".join(["%s"] * len(target_cols)) + ")"
        sub_chunk = 1000
        cur = raw_conn.cursor()
        try:
            for i in range(0, len(rows), sub_chunk):
                part = rows[i : i + sub_chunk]
                values_sql = ", ".join([row_tpl] * len(part))
                flat_params: List[Any] = []
                for r in part:
                    flat_params.extend(r)
                cur.execute(f"INSERT INTO {fq} ({cols_sql}) VALUES {values_sql}", flat_params)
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
        fq_stg = qualify_table(schema_name, staging_table, self.dialect_name)
        fq_tgt = qualify_table(schema_name, target_table, self.dialect_name)
        keys = resolve_target_key_cols(key_cols, target_cols)
        key_lowers = {k.lower() for k in keys}
        non_keys = [c for c in target_cols if c.lower() not in key_lowers]
        cols_csv = ", ".join(quote_ident(c, self.dialect_name) for c in target_cols)
        if non_keys:
            updates = ", ".join(
                f"{quote_ident(c, self.dialect_name)} = VALUES({quote_ident(c, self.dialect_name)})" for c in non_keys
            )
            sql = f"INSERT INTO {fq_tgt} ({cols_csv}) SELECT {cols_csv} FROM {fq_stg} ON DUPLICATE KEY UPDATE {updates}"
        else:
            sql = f"INSERT IGNORE INTO {fq_tgt} ({cols_csv}) SELECT {cols_csv} FROM {fq_stg}"
        cur = raw_conn.cursor()
        try:
            cur.execute(sql)
            raw_conn.commit()
        except BaseException as exc:
            _tag_exc(exc, stage="merge", sql=sql)
            try:
                raw_conn.rollback()
            except Exception:
                pass
            raise
        finally:
            cur.close()
        return sql
