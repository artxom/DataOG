"""SQLite 协议适配器：WAL 事务批量写入 + ON CONFLICT 主键合并 + 同库内推 (engines/sqlite_engine.py)."""

from __future__ import annotations

from typing import Any, List, Optional, Sequence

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

    @staticmethod
    def _is_missing_conflict_constraint_error(exc: BaseException) -> bool:
        low = str(exc or "").lower()
        return "on conflict clause does not match" in low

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
        fq_stg = qualify_table(schema_name, staging_table, "SQLITE")
        fq_tgt = qualify_table(schema_name, target_table, "SQLITE")
        keys = resolve_target_key_cols(key_cols, target_cols)
        if not keys:
            raise ValueError("SQLite 主键合并模式必须至少指定 1 个主键列")
        cmode = "skip" if str(conflict_mode or "update").strip().lower() == "skip" else "update"
        key_lowers = {k.lower() for k in keys}
        non_keys = [c for c in target_cols if c.lower() not in key_lowers]
        cols_csv = ", ".join(quote_ident(c, "SQLITE") for c in target_cols)
        keys_csv = ", ".join(quote_ident(k, "SQLITE") for k in keys)

        def _exec_logical_merge() -> str:
            tgt_ref = quote_ident(target_table, "SQLITE")
            on_upd = " AND ".join(
                f"{tgt_ref}.{quote_ident(k, 'SQLITE')} = s.{quote_ident(k, 'SQLITE')}" for k in keys
            )
            on_ins = " AND ".join(
                f"t.{quote_ident(k, 'SQLITE')} = s.{quote_ident(k, 'SQLITE')}" for k in keys
            )
            s_cols_csv = ", ".join(f"s.{quote_ident(c, 'SQLITE')}" for c in target_cols)
            stmts: List[str] = []
            if cmode == "update" and non_keys:
                set_clause = ", ".join(
                    f"{quote_ident(c, 'SQLITE')} = (SELECT s.{quote_ident(c, 'SQLITE')} FROM {fq_stg} s WHERE {on_upd} ORDER BY s.rowid DESC LIMIT 1)"
                    for c in non_keys
                )
                stmts.append(
                    f"UPDATE {fq_tgt} SET {set_clause} WHERE EXISTS (SELECT 1 FROM {fq_stg} s WHERE {on_upd})"
                )
            stmts.append(
                f"INSERT INTO {fq_tgt} ({cols_csv}) SELECT {s_cols_csv} FROM {fq_stg} s "
                f"WHERE s.rowid IN (SELECT MAX(rowid) FROM {fq_stg} GROUP BY {keys_csv}) "
                f"AND NOT EXISTS (SELECT 1 FROM {fq_tgt} t WHERE {on_ins})"
            )
            cur = raw_conn.cursor()
            cur_sql = ""
            explicit_tx = False
            try:
                if getattr(raw_conn, "isolation_level", "") is None and not getattr(raw_conn, "in_transaction", False):
                    cur.execute("BEGIN")
                    explicit_tx = True
                for st in stmts:
                    cur_sql = st
                    cur.execute(st)
                if explicit_tx:
                    cur.execute("COMMIT")
                else:
                    raw_conn.commit()
            except BaseException as exc:
                _tag_exc(exc, stage="merge", sql=cur_sql)
                try:
                    if explicit_tx:
                        cur.execute("ROLLBACK")
                    else:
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
