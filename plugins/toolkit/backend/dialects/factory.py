"""数据库方言工厂与 db_type 别名路由 (dialects/factory.py)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from ..db_session import ManagedDbSession
from .base import DialectAdapter
from .dws import DwsDialectAdapter
from .generic import MysqlStyleDialectAdapter, OracleStyleDialectAdapter
from .inceptor import InceptorDialectAdapter
from .postgresql import PostgresDialectAdapter
from .sqlite import SqliteDialectAdapter

_DWS_TYPES = frozenset({"DWS", "GAUSSDB", "GAUSSDB_DWS", "OPENGAUSS", "HUAWEI_DWS", "MOGDB", "VASTBASE"})
_PG_TYPES = frozenset({"POSTGRESQL", "POSTGRES", "PG", "PGSQL", "KINGBASE", "KINGBASE_PG", "KINGBASEES_PG", "GREENPLUM"})
_INCEPTOR_TYPES = frozenset({"INCEPTOR", "TRANSWARP_INCEPTOR", "TDH", "ARGODB", "HOLODESK", "HIVE"})
_ORA_TYPES = frozenset({"DM", "DM8", "DAMENG", "KINGBASE_ORA", "OCEANBASE_ORA", "ORACLE"})
_MYSQL_TYPES = frozenset({"MYSQL", "MARIADB", "OCEANBASE", "OCEANBASE_MYSQL", "GOLDENDB", "TIDB", "DORIS", "STARROCKS"})
_SQLITE_TYPES = frozenset({"SQLITE", "SQLITE3"})


def normalize_db_type(raw_db_type: str) -> str:
    clean = str(raw_db_type or "").strip().upper().replace("-", "_").replace(" ", "_")
    if clean in _DWS_TYPES:
        return "DWS"
    if clean in _PG_TYPES:
        return "POSTGRESQL"
    if clean in ("ARGODB", "HOLODESK"):
        return "ARGODB"
    if clean in _INCEPTOR_TYPES:
        return "INCEPTOR"
    if clean in ("DM", "DM8", "DAMENG"):
        return "DM8"
    if clean in _ORA_TYPES:
        return clean
    if clean in _MYSQL_TYPES:
        return clean
    if clean in _SQLITE_TYPES:
        return "SQLITE"
    return clean or "POSTGRESQL"


def create_dialect_adapter(
    db_type: str,
    *,
    default_schema: str = "",
    session: Optional[ManagedDbSession] = None,
) -> DialectAdapter:
    """根据 db_type 实例化对应的方言适配器，可选立即探测运行期模式."""
    norm = normalize_db_type(db_type)
    adapter: DialectAdapter
    if norm == "DWS":
        adapter = DwsDialectAdapter(db_type=norm, default_schema=default_schema)
    elif norm == "POSTGRESQL":
        adapter = PostgresDialectAdapter(db_type=norm, default_schema=default_schema)
    elif norm in ("INCEPTOR", "ARGODB"):
        adapter = InceptorDialectAdapter(db_type=norm, default_schema=default_schema)
    elif norm == "SQLITE":
        adapter = SqliteDialectAdapter(db_type=norm, default_schema=default_schema)
    elif norm in _ORA_TYPES:
        adapter = OracleStyleDialectAdapter(db_type=norm, default_schema=default_schema)
    elif norm in _MYSQL_TYPES:
        adapter = MysqlStyleDialectAdapter(db_type=norm, default_schema=default_schema)
    else:
        adapter = PostgresDialectAdapter(db_type=norm, default_schema=default_schema)

    if session is not None:
        try:
            adapter.probe_runtime_mode(session)
        except Exception:
            pass
    return adapter


def describe_connection_dialect(profile_dict: Dict[str, Any]) -> Dict[str, Any]:
    """为前端连接列表附着方言能力摘要徽章（无需连库）."""
    db_type = str(profile_dict.get("db_type") or "")
    adapter = create_dialect_adapter(db_type, default_schema=str(profile_dict.get("default_schema") or ""))
    caps = adapter.capabilities
    tags: List[str] = []
    if caps.supports_split_partition:
        tags.append("SPLIT 分区")
    if caps.supports_transactional_ddl:
        tags.append("单表回滚")
    elif caps.default_commit_mode == "per_day":
        tags.append("按天提交")
    if caps.supports_insert_overwrite:
        tags.append("OVERWRITE / ACID")
    if not caps.rowcount_reliable:
        tags.append("计数核验")
    return {
        "dialect_id": caps.dialect_id,
        "display_name": caps.display_name,
        "capabilities": caps.to_dict(),
        "tags": tags,
    }
