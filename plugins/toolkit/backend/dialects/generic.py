"""信创与通用关系型/数仓数据库扩展适配器 (dialects/generic.py).

面向未来国产信创与主流企业数据源扩展：
- Oracle 风格：DM8 (达梦)、KINGBASE_ORA (人大金仓 ORA 模式)、OCEANBASE_ORA、ORACLE
- MySQL / MPP 风格：MYSQL、OCEANBASE_MYSQL、GOLDENDB、DORIS、STARROCKS
"""

from __future__ import annotations

import datetime
import re
from typing import Any, Dict, List, Sequence, Tuple

from ..db_session import ManagedDbSession
from .base import (
    SYSTEM_SCHEMAS,
    ColumnMeta,
    DateFormatKind,
    DayStepAction,
    DialectAdapter,
    DialectCapabilities,
    PartitionInfo,
    TableInspectMeta,
    clean_column_name_input,
    compile_table_rule,
    format_ratio_literal,
    is_string_column_type,
    pattern_matches,
)


class OracleStyleDialectAdapter(DialectAdapter):
    """达梦 DM8 / 人大金仓 ORA / OceanBase-Oracle / Oracle 通用适配器."""

    def __init__(self, *, db_type: str = "DM8", default_schema: str = "") -> None:
        super().__init__(db_type=db_type, default_schema=default_schema)
        self.sql_compatibility = "ORA"

    @property
    def capabilities(self) -> DialectCapabilities:
        label_map = {
            "DM8": "达梦 DM8",
            "KINGBASE_ORA": "人大金仓 (ORA 模式)",
            "OCEANBASE_ORA": "OceanBase (Oracle 模式)",
            "ORACLE": "Oracle",
        }
        did = self.db_type or "DM8"
        return DialectCapabilities(
            dialect_id=did,
            display_name=label_map.get(did, did),
            identifier_quote='"',
            supports_transactional_ddl=False,  # DDL 会触发隐式提交，默认走纯 DML 保障单表原子回滚
            supports_dml_rollback=True,
            supports_savepoint=True,
            supports_split_partition=False,
            supports_insert_overwrite=False,
            supports_acid_delete=True,
            rowcount_reliable=True,
            default_commit_mode="per_table",
            supports_session_kill=True,
            supports_ddl_extract=True,
            supports_physical_tuning=False,
            notes="DDL 存在隐式提交语义，默认采用纯 DML (DELETE + INSERT) 保障单表原子事务回滚",
        )

    def get_current_schema(self, session: ManagedDbSession) -> str:
        cur = session.probe_scalar("SELECT SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA') FROM DUAL", default="")
        if cur:
            return str(cur).strip()
        return self.default_schema

    def format_limit_one_query(self, select_sql: str) -> str:
        return f"SELECT * FROM ({select_sql}) WHERE ROWNUM = 1"

    def format_random_sample_predicate(self, percent: float) -> str:
        if percent >= 100.0:
            return ""
        return f"DBMS_RANDOM.VALUE < {format_ratio_literal(percent)}"

    def format_where_with_limit(self, where_expr: str, limit_rows: int) -> str:
        if limit_rows > 0:
            base = f"({where_expr})" if " OR " in where_expr.upper() else where_expr
            return f"WHERE {base} AND ROWNUM <= {int(limit_rows)}"
        return f"WHERE {where_expr}"

    def format_date_literal(self, d: datetime.date, fmt: DateFormatKind, col_raw_type: str = "") -> str:
        if fmt == DateFormatKind.YYYYMMDD:
            return f"'{d.strftime('%Y%m%d')}'"
        if fmt == DateFormatKind.YYYY_MM_DD:
            return f"'{d.strftime('%Y-%m-%d')}'"
        if fmt == DateFormatKind.YYYY_SLASH_MM_DD:
            return f"'{d.strftime('%Y/%m/%d')}'"
        if fmt == DateFormatKind.INT_YYYYMMDD:
            return d.strftime("%Y%m%d")
        if fmt == DateFormatKind.TIMESTAMP_RANGE:
            if is_string_column_type(col_raw_type):
                return f"'{d.strftime('%Y-%m-%d')} 00:00:00'"
            return f"TO_TIMESTAMP('{d.strftime('%Y-%m-%d')} 00:00:00', 'YYYY-MM-DD HH24:MI:SS')"
        if is_string_column_type(col_raw_type):
            return f"'{d.strftime('%Y-%m-%d')}'"
        return f"TO_DATE('{d.strftime('%Y-%m-%d')}', 'YYYY-MM-DD')"

    def format_target_date_select_expr(
        self,
        col_name: str,
        source_date: datetime.date,
        target_date: datetime.date,
        fmt: DateFormatKind,
        col_raw_type: str = "",
    ) -> str:
        if fmt == DateFormatKind.TIMESTAMP_RANGE:
            delta_days = (target_date - source_date).days
            qcol = self.quote_ident(col_name)
            if delta_days == 0:
                return qcol
            if is_string_column_type(col_raw_type):
                return self.format_string_timestamp_select_expr(qcol, target_date)
            sign = "+" if delta_days > 0 else "-"
            return f"({qcol} {sign} NUMTODSINTERVAL({abs(delta_days)}, 'DAY'))"
        return self.format_date_literal(target_date, fmt, col_raw_type)

    def resolve_tables(
        self,
        session: ManagedDbSession,
        *,
        selected_tables: Sequence[str],
        table_patterns: str,
        escape_underscore: bool = True,
    ) -> List[Tuple[str, str]]:
        cur_schema = self.get_current_schema(session)
        rules: List[Tuple[str, str, bool]] = []
        for fq in selected_tables or ():
            s, t, _ = compile_table_rule(fq, default_schema=cur_schema, escape_underscore=True)
            if t:
                rules.append((s or cur_schema, t, False))
        for raw_line in re.split(r"[,，;\n]+", str(table_patterns or "")):
            tok = raw_line.strip()
            if not tok:
                continue
            s, t, is_wild = compile_table_rule(tok, default_schema=cur_schema, escape_underscore=escape_underscore)
            if t:
                rules.append((s or cur_schema, t, is_wild))
        if not rules:
            return []

        rows = session.query_all("SELECT OWNER, TABLE_NAME FROM ALL_TABLES ORDER BY 1, 2")
        matched: List[Tuple[str, str]] = []
        seen: set[Tuple[str, str]] = set()
        for r in rows:
            own = str(r[0] or "")
            tbl = str(r[1] or "")
            if own.lower() in SYSTEM_SCHEMAS:
                continue
            for sp, tp, is_wild in rules:
                eff_esc = True if not is_wild else escape_underscore
                if pattern_matches(own, sp, escape_underscore=eff_esc) and pattern_matches(
                    tbl, tp, escape_underscore=eff_esc
                ):
                    key = (own, tbl)
                    if key not in seen:
                        seen.add(key)
                        matched.append(key)
                    break
        matched.sort(key=lambda x: (x[0].lower(), x[1].lower()))
        return matched

    def inspect_table(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
        date_column: str,
        source_date: datetime.date,
        options: Dict[str, Any],
    ) -> TableInspectMeta:
        meta = TableInspectMeta(schema_name=schema_name, table_name=table_name, sql_compatibility="ORA")
        col_rows = session.query_all(
            """
            SELECT COLUMN_ID, COLUMN_NAME, DATA_TYPE, DATA_LENGTH, NULLABLE
            FROM ALL_TAB_COLUMNS
            WHERE UPPER(OWNER) = UPPER(?) AND UPPER(TABLE_NAME) = UPPER(?)
            ORDER BY COLUMN_ID
            """,
            (schema_name, table_name),
        )
        if not col_rows:
            meta.blockers.append(f"物理表 [{schema_name}.{table_name}] 不存在或无权限读取列元数据")
            return meta
        target_col_low = clean_column_name_input(date_column).lower()
        for cr in col_rows:
            cname = str(cr[1])
            dtype = str(cr[2] or "")
            dlen = cr[3]
            raw_type = f"{dtype}({dlen})" if dlen and "CHAR" in dtype.upper() else dtype
            cm = ColumnMeta(
                name=cname,
                raw_type=raw_type,
                ordinal=int(cr[0] or 0),
                is_nullable=str(cr[4] or "Y").upper() != "N",
            )
            meta.columns.append(cm)
            if cname.lower() == target_col_low:
                meta.date_column = cm
        if meta.date_column is None:
            meta.blockers.append(f"缺失日期字段 [{date_column}]")
            return meta

        override = str((options or {}).get("date_format_override") or "auto")
        fmt, src_desc, has_time = self.probe_date_format(
            session, schema_name, table_name, meta.date_column, source_date, override=override
        )
        meta.detected_date_format = fmt
        meta.format_detection_source = src_desc
        meta.has_non_midnight_time = has_time
        return meta

    def describe_table_strategy(
        self,
        meta: TableInspectMeta,
        target_dates: Sequence[datetime.date],
        options: Dict[str, Any],
    ) -> str:
        if meta.blockers:
            return "阻断（无法执行）"
        return f"{self.capabilities.display_name} 纯 DML 单表事务 (DELETE + INSERT)"

    def build_day_steps(
        self,
        meta: TableInspectMeta,
        live_part_info: PartitionInfo,
        source_date: datetime.date,
        target_date: datetime.date,
        options: Dict[str, Any],
    ) -> List[DayStepAction]:
        _ = live_part_info
        return self.build_standard_delete_insert_steps(meta, source_date, target_date, options=options)


class MysqlStyleDialectAdapter(DialectAdapter):
    """MySQL / OceanBase-MySQL / GoldenDB / Doris / StarRocks 通用适配器."""

    def __init__(self, *, db_type: str = "MYSQL", default_schema: str = "") -> None:
        super().__init__(db_type=db_type, default_schema=default_schema)
        self.sql_compatibility = "MYSQL"

    @property
    def capabilities(self) -> DialectCapabilities:
        did = self.db_type or "MYSQL"
        is_olap = did in ("DORIS", "STARROCKS")
        label_map = {
            "MYSQL": "MySQL",
            "OCEANBASE_MYSQL": "OceanBase (MySQL 模式)",
            "GOLDENDB": "GoldenDB",
            "DORIS": "Apache Doris",
            "STARROCKS": "StarRocks",
        }
        return DialectCapabilities(
            dialect_id=did,
            display_name=label_map.get(did, did),
            identifier_quote="`",
            supports_transactional_ddl=False,
            supports_dml_rollback=not is_olap,
            supports_savepoint=not is_olap,
            supports_split_partition=False,
            supports_insert_overwrite=is_olap,
            supports_acid_delete=True,
            rowcount_reliable=not is_olap,
            default_commit_mode="per_day" if is_olap else "per_table",
            supports_session_kill=True,
            supports_ddl_extract=True,
            supports_physical_tuning=False,
            notes="支持 information_schema 元数据探测与纯 DML 安全按日复制",
        )

    def get_current_schema(self, session: ManagedDbSession) -> str:
        cur = session.probe_scalar("SELECT DATABASE()", default="")
        if cur:
            return str(cur).strip()
        return self.default_schema

    def format_string_timestamp_select_expr(self, qcol: str, target_date: datetime.date) -> str:
        return f"CONCAT('{target_date.strftime('%Y-%m-%d')}', SUBSTR({qcol}, 11))"

    def format_random_sample_predicate(self, percent: float) -> str:
        if percent >= 100.0:
            return ""
        return f"RAND() < {format_ratio_literal(percent)}"

    def format_target_date_select_expr(
        self,
        col_name: str,
        source_date: datetime.date,
        target_date: datetime.date,
        fmt: DateFormatKind,
        col_raw_type: str = "",
    ) -> str:
        if fmt == DateFormatKind.TIMESTAMP_RANGE:
            delta_days = (target_date - source_date).days
            qcol = self.quote_ident(col_name)
            if delta_days == 0:
                return qcol
            if is_string_column_type(col_raw_type):
                return self.format_string_timestamp_select_expr(qcol, target_date)
            return f"DATE_ADD({qcol}, INTERVAL {delta_days} DAY)"
        return self.format_date_literal(target_date, fmt, col_raw_type)

    def resolve_tables(
        self,
        session: ManagedDbSession,
        *,
        selected_tables: Sequence[str],
        table_patterns: str,
        escape_underscore: bool = True,
    ) -> List[Tuple[str, str]]:
        cur_schema = self.get_current_schema(session)
        rules: List[Tuple[str, str, bool]] = []
        for fq in selected_tables or ():
            s, t, _ = compile_table_rule(fq, default_schema=cur_schema, escape_underscore=True)
            if t:
                rules.append((s or cur_schema, t, False))
        for raw_line in re.split(r"[,，;\n]+", str(table_patterns or "")):
            tok = raw_line.strip()
            if not tok:
                continue
            s, t, is_wild = compile_table_rule(tok, default_schema=cur_schema, escape_underscore=escape_underscore)
            if t:
                rules.append((s or cur_schema, t, is_wild))
        if not rules:
            return []

        rows = session.query_all(
            "SELECT TABLE_SCHEMA, TABLE_NAME FROM information_schema.tables WHERE TABLE_TYPE = 'BASE TABLE' ORDER BY 1, 2"
        )
        matched: List[Tuple[str, str]] = []
        seen: set[Tuple[str, str]] = set()
        for r in rows:
            sch = str(r[0] or "")
            tbl = str(r[1] or "")
            if sch.lower() in SYSTEM_SCHEMAS:
                continue
            for sp, tp, is_wild in rules:
                eff_esc = True if not is_wild else escape_underscore
                if pattern_matches(sch, sp, escape_underscore=eff_esc) and pattern_matches(
                    tbl, tp, escape_underscore=eff_esc
                ):
                    key = (sch, tbl)
                    if key not in seen:
                        seen.add(key)
                        matched.append(key)
                    break
        matched.sort(key=lambda x: (x[0].lower(), x[1].lower()))
        return matched

    def inspect_table(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
        date_column: str,
        source_date: datetime.date,
        options: Dict[str, Any],
    ) -> TableInspectMeta:
        meta = TableInspectMeta(schema_name=schema_name, table_name=table_name, sql_compatibility="MYSQL")
        col_rows = session.query_all(
            """
            SELECT ORDINAL_POSITION, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE, COLUMN_KEY, EXTRA
            FROM information_schema.columns
            WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s
            ORDER BY ORDINAL_POSITION
            """,
            (schema_name, table_name),
        )
        if not col_rows:
            meta.blockers.append(f"物理表 [{schema_name}.{table_name}] 不存在或无权限读取列元数据")
            return meta
        target_col_low = clean_column_name_input(date_column).lower()
        for cr in col_rows:
            cname = str(cr[1])
            extra_s = str(cr[5] or "").lower()
            is_pk = str(cr[4] or "").upper() == "PRI"
            cm = ColumnMeta(
                name=cname,
                raw_type=str(cr[2] or ""),
                ordinal=int(cr[0] or 0),
                is_nullable=str(cr[3] or "YES").upper() != "NO",
                is_primary_key=is_pk,
                is_generated=("generated" in extra_s),
            )
            meta.columns.append(cm)
            if is_pk:
                meta.pk_columns.append(cname)
            if cname.lower() == target_col_low:
                meta.date_column = cm
        if meta.date_column is None:
            meta.blockers.append(f"缺失日期字段 [{date_column}]")
            return meta
        if meta.pk_columns and meta.date_column.name not in meta.pk_columns:
            meta.unique_constraints_missing_date.append(f"PRIMARY KEY({','.join(meta.pk_columns)})")
            meta.warnings.append(f"主键不含日期列 [{','.join(meta.pk_columns)}]，跨日复制可能触发主键冲突")

        override = str((options or {}).get("date_format_override") or "auto")
        fmt, src_desc, has_time = self.probe_date_format(
            session, schema_name, table_name, meta.date_column, source_date, override=override
        )
        meta.detected_date_format = fmt
        meta.format_detection_source = src_desc
        meta.has_non_midnight_time = has_time
        return meta

    def describe_table_strategy(
        self,
        meta: TableInspectMeta,
        target_dates: Sequence[datetime.date],
        options: Dict[str, Any],
    ) -> str:
        if meta.blockers:
            return "阻断（无法执行）"
        return f"{self.capabilities.display_name} (DELETE + INSERT)"

    def build_day_steps(
        self,
        meta: TableInspectMeta,
        live_part_info: PartitionInfo,
        source_date: datetime.date,
        target_date: datetime.date,
        options: Dict[str, Any],
    ) -> List[DayStepAction]:
        _ = live_part_info
        return self.build_standard_delete_insert_steps(meta, source_date, target_date, options=options)
