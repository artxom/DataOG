"""多数据库方言适配包出口 (dialects/__init__.py)."""

from __future__ import annotations

from .base import (
    SYSTEM_SCHEMAS,
    ColumnMeta,
    DateFormatKind,
    DayStepAction,
    DialectAdapter,
    DialectCapabilities,
    ParsedTargetDates,
    PartitionInfo,
    PartitionRangeItem,
    TableInspectMeta,
    compile_table_rule,
    parse_pg_array_text,
    parse_single_date,
    parse_target_dates,
    pattern_matches,
    try_parse_boundary_date,
)
from .dws import DwsDialectAdapter
from .factory import create_dialect_adapter, describe_connection_dialect, normalize_db_type
from .generic import MysqlStyleDialectAdapter, OracleStyleDialectAdapter
from .inceptor import InceptorDialectAdapter
from .postgresql import PostgresDialectAdapter
from .sqlite import SqliteDialectAdapter

__all__ = [
    "SYSTEM_SCHEMAS",
    "ColumnMeta",
    "DateFormatKind",
    "DayStepAction",
    "DialectAdapter",
    "DialectCapabilities",
    "DwsDialectAdapter",
    "InceptorDialectAdapter",
    "MysqlStyleDialectAdapter",
    "OracleStyleDialectAdapter",
    "ParsedTargetDates",
    "PartitionInfo",
    "PartitionRangeItem",
    "PostgresDialectAdapter",
    "SqliteDialectAdapter",
    "TableInspectMeta",
    "compile_table_rule",
    "create_dialect_adapter",
    "describe_connection_dialect",
    "normalize_db_type",
    "parse_pg_array_text",
    "parse_single_date",
    "parse_target_dates",
    "pattern_matches",
    "try_parse_boundary_date",
]
