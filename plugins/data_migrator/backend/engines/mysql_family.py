"""MySQL / OceanBase / TiDB / GBase 协议适配器：SSCursor 无缓冲流式读 + 多行动态封包批量写 + ON DUPLICATE KEY (engines/mysql_family.py)."""

from __future__ import annotations

from typing import Any, Iterator, List, Optional, Sequence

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
        conflict_mode: str = "update",
        has_physical_unique_key: Optional[bool] = None,
    ) -> str:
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

        if has_physical_unique_key is True:
            if cmode == "update" and non_keys:
                updates = ", ".join(
                    f"{quote_ident(c, dt)} = VALUES({quote_ident(c, dt)})" for c in non_keys
                )
                stmts = [
                    f"INSERT INTO {fq_tgt} ({cols_csv}) SELECT {cols_csv} FROM {fq_stg} ON DUPLICATE KEY UPDATE {updates}"
                ]
            else:
                stmts = [f"INSERT IGNORE INTO {fq_tgt} ({cols_csv}) SELECT {cols_csv} FROM {fq_stg}"]
        else:
            on_clause = " AND ".join(f"t.{quote_ident(k, dt)} = s.{quote_ident(k, dt)}" for k in keys)
            s_cols_csv = ", ".join(f"s.{quote_ident(c, dt)}" for c in target_cols)
            first_key = quote_ident(keys[0], dt)
            stmts = []
            if cmode == "update" and non_keys:
                set_clause = ", ".join(f"t.{quote_ident(c, dt)} = s.{quote_ident(c, dt)}" for c in non_keys)
                stmts.append(f"UPDATE {fq_tgt} t INNER JOIN {fq_stg} s ON ({on_clause}) SET {set_clause}")
            stmts.append(
                f"INSERT INTO {fq_tgt} ({cols_csv}) SELECT {s_cols_csv} "
                f"FROM {fq_stg} s LEFT JOIN {fq_tgt} t ON ({on_clause}) WHERE t.{first_key} IS NULL"
            )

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
