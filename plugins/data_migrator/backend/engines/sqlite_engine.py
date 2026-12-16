"""SQLite 协议适配器：WAL 事务批量写入 + ON CONFLICT 主键合并 + 同库内推 (engines/sqlite_engine.py)."""

from __future__ import annotations

from typing import Any, Sequence

from ..type_mapper import qualify_table, quote_ident
from .base import BaseProtocolAdapter, _tag_exc, resolve_target_key_cols


class SqliteAdapter(BaseProtocolAdapter):
    dialect_name = "SQLITE"
    max_writer_concurrency = 1  # SQLite 单文件单写锁，顺序大事务批量写吞吐最高且零锁争用

    def _truncate_sql(self, fq_table: str) -> str:
        return f"DELETE FROM {fq_table}"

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
        fq = qualify_table(schema_name, table_name, "SQLITE")
        cols_sql = ", ".join(quote_ident(c, "SQLITE") for c in target_cols)
        qmarks = ", ".join(["?"] * len(target_cols))
        sql = f"INSERT INTO {fq} ({cols_sql}) VALUES ({qmarks})"
        cur = raw_conn.cursor()
        try:
            cur.executemany(sql, rows)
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
        fq_stg = qualify_table(schema_name, staging_table, "SQLITE")
        fq_tgt = qualify_table(schema_name, target_table, "SQLITE")
        keys = resolve_target_key_cols(key_cols, target_cols)
        if not keys:
            raise ValueError("SQLite 主键合并模式必须至少指定 1 个主键列")
        key_lowers = {k.lower() for k in keys}
        non_keys = [c for c in target_cols if c.lower() not in key_lowers]
        cols_csv = ", ".join(quote_ident(c, "SQLITE") for c in target_cols)
        keys_csv = ", ".join(quote_ident(k, "SQLITE") for k in keys)
        if non_keys:
            updates = ", ".join(
                f"{quote_ident(c, 'SQLITE')} = excluded.{quote_ident(c, 'SQLITE')}" for c in non_keys
            )
            sql = (
                f"INSERT INTO {fq_tgt} ({cols_csv}) SELECT {cols_csv} FROM {fq_stg} "
                f"WHERE true ON CONFLICT({keys_csv}) DO UPDATE SET {updates}"
            )
        else:
            sql = (
                f"INSERT INTO {fq_tgt} ({cols_csv}) SELECT {cols_csv} FROM {fq_stg} "
                f"WHERE true ON CONFLICT({keys_csv}) DO NOTHING"
            )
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
