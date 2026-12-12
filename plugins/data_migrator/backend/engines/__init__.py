"""数据库协议适配器工厂路由 (engines/__init__.py)."""

from __future__ import annotations

from ..type_mapper import normalize_dialect
from .base import BaseProtocolAdapter, CancelToken, JobAbortedError, build_select_expressions, run_decoupled_db2db_table
from .doris_starrocks import DorisStarRocksAdapter
from .inceptor import InceptorAdapter
from .jdbc_batch import JdbcBatchAdapter
from .mysql_family import MysqlFamilyAdapter
from .pg_dws import PgDwsAdapter
from .sqlite_engine import SqliteAdapter


def get_protocol_adapter(db_type: str) -> BaseProtocolAdapter:
    dt = normalize_dialect(db_type)
    if dt == "SQLITE":
        return SqliteAdapter()
    if dt in ("DWS", "PGSQL", "KINGBASE"):
        return PgDwsAdapter(dialect_name=dt)
    if dt in ("DORIS", "STARROCKS"):
        return DorisStarRocksAdapter(dialect_name=dt)
    if dt in ("MYSQL", "OCEANBASE", "TIDB", "GBASE"):
        return MysqlFamilyAdapter(dialect_name=dt)
    if dt == "INCEPTOR":
        return InceptorAdapter()
    if dt in ("DM8", "ORACLE", "DB2", "CUSTOM_JDBC"):
        return JdbcBatchAdapter(dialect_name=dt)
    return JdbcBatchAdapter(dialect_name=dt)


__all__ = [
    "BaseProtocolAdapter",
    "CancelToken",
    "JobAbortedError",
    "build_select_expressions",
    "get_protocol_adapter",
    "run_decoupled_db2db_table",
]
