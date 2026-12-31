"""SQLite 方言适配器 — 供离线 SDK 沙箱与全链路自动化集成测试使用 (dialects/sqlite.py)."""

from __future__ import annotations

import datetime
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..db_session import ManagedDbSession
from ..ddl_sanitizer import (
    is_ddl_sync_backup_table,
    is_system_schema,
    make_safe_backup_name,
    parse_ddl_sync_backup_table,
)
from .base import (
    ColumnMeta,
    DateFormatKind,
    DayStepAction,
    DialectAdapter,
    DialectCapabilities,
    PartitionInfo,
    TableInspectMeta,
    clean_column_name_input,
    compile_table_rule,
    is_string_column_type,
    pattern_matches,
)


class SqliteDialectAdapter(DialectAdapter):
    """SQLite 适配器（完整支持事务回滚、主键冲突检测、多种日期文本/整型/时间戳格式）."""

    @property
    def capabilities(self) -> DialectCapabilities:
        return DialectCapabilities(
            dialect_id="SQLITE",
            display_name="SQLite (离线沙箱)",
            identifier_quote='"',
            supports_transactional_ddl=True,
            supports_dml_rollback=True,
            supports_savepoint=True,
            supports_split_partition=False,
            supports_insert_overwrite=False,
            supports_acid_delete=True,
            rowcount_reliable=True,
            default_commit_mode="per_table",
            supports_session_kill=False,
            supports_ddl_extract=True,
            supports_physical_tuning=False,
            notes="支持单表原子事务回滚与 SAVEPOINT，适用于离线功能验证与单测",
        )

    def format_fq_table(self, schema_name: str, table_name: str) -> str:
        if schema_name and schema_name.lower() != "main":
            return f"{self.quote_ident(schema_name)}.{self.quote_ident(table_name)}"
        return self.quote_ident(table_name)

    def get_current_schema(self, session: ManagedDbSession) -> str:
        return self.default_schema or "main"

    def format_date_literal(self, d: datetime.date, fmt: DateFormatKind, col_raw_type: str = "") -> str:
        if fmt == DateFormatKind.YYYYMMDD:
            return f"'{d.strftime('%Y%m%d')}'"
        if fmt == DateFormatKind.YYYY_SLASH_MM_DD:
            return f"'{d.strftime('%Y/%m/%d')}'"
        if fmt == DateFormatKind.INT_YYYYMMDD:
            return d.strftime("%Y%m%d")
        if fmt == DateFormatKind.TIMESTAMP_RANGE:
            return f"'{d.strftime('%Y-%m-%d')} 00:00:00'"
        return f"'{d.strftime('%Y-%m-%d')}'"

    def format_random_sample_predicate(self, percent: float) -> str:
        if percent >= 100.0:
            return ""
        threshold = max(1, min(9999, int(round(float(percent) * 100.0))))
        return f"((RANDOM() & 9223372036854775807) % 10000) < {threshold}"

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
            return f"datetime({qcol}, '{sign}{abs(delta_days)} days')"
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
            "SELECT name, type FROM sqlite_master WHERE type IN ('table', 'view') AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
        matched: List[Tuple[str, str]] = []
        seen: set[Tuple[str, str]] = set()
        for r in rows:
            tname = str(r[0] or "")
            obj_type = str(r[1] or "table").lower() if len(r) > 1 else "table"
            for sp, tp, is_wild in rules:
                # 通配符仅匹配物理表；显式点名的视图保留以便预检显式标红阻断
                if is_wild and obj_type != "table":
                    continue
                eff_esc = True if not is_wild else escape_underscore
                if pattern_matches(cur_schema, sp, escape_underscore=eff_esc) and pattern_matches(
                    tname, tp, escape_underscore=eff_esc
                ):
                    key = (cur_schema, tname)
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
        meta = TableInspectMeta(schema_name=schema_name or "main", table_name=table_name, sql_compatibility="SQLITE")
        obj = session.query_one(
            "SELECT type FROM sqlite_master WHERE name = ? AND type IN ('table', 'view')",
            (table_name,),
        )
        if not obj:
            meta.blockers.append(f"物理表 [{table_name}] 不存在")
            return meta
        if str(obj[0]).lower() == "view":
            meta.object_type = "VIEW"
            meta.blockers.append("目标对象为视图而非物理表，无法写入复制数据")
            return meta

        qtbl = self.quote_ident(table_name)
        # 优先使用 table_xinfo 以识别 SQLite 3.31+ 生成列 (hidden IN (2, 3))
        try:
            col_rows = session.query_all(f"PRAGMA table_xinfo({qtbl})")
            has_hidden = True
        except Exception:
            col_rows = session.query_all(f"PRAGMA table_info({qtbl})")
            has_hidden = False

        target_col_low = clean_column_name_input(date_column).lower()
        pk_cols: List[Tuple[int, str]] = []
        for cr in col_rows:
            cid = int(cr[0])
            cname = str(cr[1])
            ctype = str(cr[2] or "TEXT")
            notnull = bool(cr[3])
            pk_ord = int(cr[5] or 0)
            hidden = int(cr[6] or 0) if (has_hidden and len(cr) > 6) else 0
            if hidden == 1:
                continue  # 隐藏辅助列
            is_gen = hidden in (2, 3)
            cm = ColumnMeta(
                name=cname,
                raw_type=ctype,
                ordinal=cid + 1,
                is_nullable=not notnull,
                is_primary_key=pk_ord > 0,
                is_generated=is_gen,
            )
            meta.columns.append(cm)
            if pk_ord > 0:
                pk_cols.append((pk_ord, cname))
            if cname.lower() == target_col_low:
                meta.date_column = cm

        if meta.date_column is None:
            meta.blockers.append(f"缺失日期字段 [{date_column}]")
            return meta
        if meta.date_column.is_generated:
            meta.blockers.append(f"日期字段 [{meta.date_column.name}] 为生成列，无法显式写入")
            return meta

        if pk_cols:
            pk_cols.sort(key=lambda x: x[0])
            meta.pk_columns = [c for _, c in pk_cols]
            if meta.date_column.name not in meta.pk_columns:
                meta.unique_constraints_missing_date.append(f"PRIMARY KEY({','.join(meta.pk_columns)})")

        # 检测唯一索引
        try:
            idx_rows = session.query_all(f"PRAGMA index_list({qtbl})")
            for idx in idx_rows:
                idx_name = str(idx[1])
                is_unique = bool(idx[2])
                origin = str(idx[3] if len(idx) > 3 else "")
                if is_unique and origin != "pk":
                    iinfo = session.query_all(f"PRAGMA index_info({self.quote_ident(idx_name)})")
                    icols = [str(r[2]) for r in iinfo if len(r) > 2 and r[2]]
                    if icols and meta.date_column.name not in icols:
                        meta.unique_constraints_missing_date.append(f"{idx_name}({','.join(icols)})")
        except Exception:
            pass

        if meta.unique_constraints_missing_date:
            meta.warnings.append(
                f"主键/唯一索引不含日期列 [{', '.join(meta.unique_constraints_missing_date)}]，跨日复制可能触发主键冲突"
            )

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
        return "SQLite 物理表 (单表事务 DELETE + INSERT)"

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

    # ------------------------------------------------------------------
    # SQLite DDL 提取、目标探查、安全备份与数据回插（供离线沙箱与端到端测试）
    # ------------------------------------------------------------------

    def probe_ddl_env(self, session: ManagedDbSession) -> Dict[str, Any]:
        ver = str(session.probe_scalar("SELECT sqlite_version()", default="3") or "3").strip()
        return {
            "is_dws": False,
            "has_tabledef_func": False,
            "has_relispartition": False,
            "has_attidentity": False,
            "has_attgenerated": False,
            "has_partkeydef": False,
            "has_jsonb": False,
            "pg_version": ver,
            "pg_ver_num": 0,
            "env_name": f"SQLite {ver} (离线沙箱)",
        }

    def extract_table_ddl(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
        *,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        _ = env
        act_schema = schema_name or self.default_schema or "main"
        row = session.query_one(
            "SELECT name, type, sql FROM sqlite_master WHERE lower(name) = lower(?) AND type IN ('table', 'view')",
            (table_name,),
        )
        if not row:
            raise ValueError(f"物理表 [{table_name}] 不存在")
        act_table = str(row[0])
        obj_type = str(row[1] or "table").lower()
        create_sql = str(row[2] or "").strip()
        if obj_type != "table" or not create_sql:
            raise ValueError(f"对象 [{act_table}] 为视图而非物理表，无法提取建表 DDL")

        idx_rows = session.query_all(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND lower(tbl_name) = lower(?) AND sql IS NOT NULL ORDER BY name",
            (act_table,),
        )
        ddl_parts = [create_sql.rstrip(";") + ";"]
        for ir in idx_rows:
            if ir and ir[0]:
                ddl_parts.append(str(ir[0]).strip().rstrip(";") + ";")

        try:
            col_rows = session.query_all(f"PRAGMA table_xinfo({self.quote_ident(act_table)})")
            col_names = [str(r[1]) for r in col_rows if len(r) <= 6 or int(r[6] or 0) != 1]
        except Exception:
            col_rows = session.query_all(f"PRAGMA table_info({self.quote_ident(act_table)})")
            col_names = [str(r[1]) for r in col_rows]

        return {
            "schema_name": act_schema,
            "table_name": act_table,
            "col_count": len(col_names),
            "storage_type": "行存(SQLite)",
            "dist_type": "NONE(单机)",
            "part_type": "普通表",
            "ddl_content": "\n".join(ddl_parts) + "\n",
            "export_time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "is_partitioned": False,
            "has_fk": "foreign key" in create_sql.lower(),
            "index_count": len(idx_rows),
            "comment_count": 0,
            "columns": col_names,
        }

    def inspect_target_table_for_sync(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
        *,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        _ = env
        act_schema = schema_name or self.default_schema or "main"
        row = session.probe_one(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND lower(name) = lower(?)",
            (table_name,),
        )
        if not row:
            return {
                "exists": False,
                "schema_exists": True,
                "actual_schema": act_schema,
                "actual_table": table_name,
                "oid": None,
                "relkind": "r",
                "has_data": False,
                "columns": [],
            }
        act_table = str(row[0])
        has_data_row = session.probe_one(f"SELECT 1 FROM {self.quote_ident(act_table)} LIMIT 1")
        try:
            col_rows = session.query_all(f"PRAGMA table_xinfo({self.quote_ident(act_table)})")
            cols = [
                {"name": str(r[1]), "raw_type": str(r[2] or "TEXT")}
                for r in col_rows
                if len(r) <= 6 or int(r[6] or 0) != 1
            ]
        except Exception:
            col_rows = session.query_all(f"PRAGMA table_info({self.quote_ident(act_table)})")
            cols = [{"name": str(r[1]), "raw_type": str(r[2] or "TEXT")} for r in col_rows]
        return {
            "exists": True,
            "schema_exists": True,
            "actual_schema": act_schema,
            "actual_table": act_table,
            "oid": act_table,
            "relkind": "r",
            "has_data": has_data_row is not None,
            "columns": cols,
        }

    def apply_lock_timeout(self, session: ManagedDbSession, seconds: int = 5) -> str:
        ms = max(1000, min(300000, int(seconds or 5) * 1000))
        sql = f"PRAGMA busy_timeout = {ms}"
        try:
            session.execute(sql)
            return sql
        except Exception:
            return ""

    def ensure_schema_exists(self, session: ManagedDbSession, schema_name: str) -> Tuple[str, Optional[str]]:
        _ = session
        return (str(schema_name or self.default_schema or "main"), None)

    def backup_existing_table(
        self,
        session: ManagedDbSession,
        target_info: Dict[str, Any],
        bak_suffix: str,
        *,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        _ = env
        act_schema = str(target_info.get("actual_schema") or "main")
        act_table = str(target_info["actual_table"])
        existing_rows = session.query_all("SELECT lower(name) FROM sqlite_master WHERE name IS NOT NULL")
        existing_low = {str(r[0]) for r in existing_rows if r and r[0]}

        bak_table = make_safe_backup_name(act_table, bak_suffix, existing_low)
        executed_sqls: List[str] = []

        # SQLite 不支持 ALTER INDEX RENAME：先移除原表上的显式索引以释放索引名，保留备份数据完好无损
        idx_rows = session.query_all(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND lower(tbl_name) = lower(?) AND sql IS NOT NULL",
            (act_table,),
        )
        dropped_idxs: List[str] = []
        for ir in idx_rows:
            iname = str(ir[0])
            drop_sql = f"DROP INDEX IF EXISTS {self.quote_ident(iname)}"
            session.execute(drop_sql)
            executed_sqls.append(drop_sql)
            dropped_idxs.append(iname)

        ren_sql = f"ALTER TABLE {self.quote_ident(act_table)} RENAME TO {self.quote_ident(bak_table)}"
        session.execute(ren_sql)
        executed_sqls.append(ren_sql)

        return {
            "backup_schema": act_schema,
            "backup_table_name": bak_table,
            "backup_full_name": self.quote_ident(bak_table),
            "backup_oid": bak_table,
            "executed_sqls": executed_sqls,
            "renamed_sequences": [],
            "renamed_indexes": dropped_idxs,
            "renamed_partitions": [],
        }

    def restore_data_from_backup(
        self,
        session: ManagedDbSession,
        new_schema: str,
        new_table: str,
        bak_schema: str,
        bak_table: str,
        *,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        _ = (new_schema, bak_schema, env)
        q_new = self.quote_ident(new_table)
        q_bak = self.quote_ident(bak_table)

        def _get_cols(qtbl: str) -> List[Tuple[str, bool]]:
            try:
                rows = session.query_all(f"PRAGMA table_xinfo({qtbl})")
                out: List[Tuple[str, bool]] = []
                for r in rows:
                    hidden = int(r[6] or 0) if len(r) > 6 else 0
                    if hidden == 1:
                        continue
                    out.append((str(r[1]), hidden in (2, 3)))
                return out
            except Exception:
                rows = session.query_all(f"PRAGMA table_info({qtbl})")
                return [(str(r[1]), False) for r in rows]

        new_cols = _get_cols(q_new)
        bak_cols = {c.lower(): c for c, _ in _get_cols(q_bak)}

        ins_cols: List[str] = []
        sel_cols: List[str] = []
        for ncol, is_gen in new_cols:
            if is_gen:
                continue
            ocol = bak_cols.get(ncol.lower())
            if ocol:
                ins_cols.append(self.quote_ident(ncol))
                sel_cols.append(self.quote_ident(ocol))

        if not ins_cols:
            return {
                "restored_rows": 0,
                "common_col_count": 0,
                "type_cast_cols": [],
                "resynced_sequences": [],
                "executed_sqls": [],
            }

        insert_sql = f"INSERT INTO {q_new} ({', '.join(ins_cols)}) SELECT {', '.join(sel_cols)} FROM {q_bak}"
        res = session.execute(insert_sql)
        restored_rows = max(0, int(res.rowcount or 0))
        return {
            "restored_rows": restored_rows,
            "common_col_count": len(ins_cols),
            "type_cast_cols": [],
            "resynced_sequences": [],
            "executed_sqls": [insert_sql],
        }

    def list_backup_tables(
        self,
        session: ManagedDbSession,
        *,
        schema_filter: str = "",
        env: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        _ = env
        sch_clean = str(schema_filter or "").strip().strip('"').lower()
        if sch_clean and sch_clean != "main":
            return []
        rows = session.query_all(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
        items: List[Dict[str, Any]] = []
        for r in rows:
            tbl = str(r[0] or "")
            parsed = parse_ddl_sync_backup_table(tbl)
            if not parsed:
                continue
            cnt = 0
            try:
                cnt_val = session.query_scalar(f"SELECT COUNT(*) FROM {self.quote_ident(tbl)}", default=0)
                cnt = max(0, int(cnt_val or 0))
            except Exception:
                cnt = 0
            items.append(
                {
                    "schema_name": "main",
                    "table_name": tbl,
                    "fq_name": f"main.{tbl}",
                    "backup_time": parsed["backup_time"],
                    "base_hint": parsed["base_hint"],
                    "row_count_est": cnt,
                    "size_bytes": 0,
                    "is_partitioned": False,
                    "exists": True,
                }
            )
        items.sort(key=lambda x: (x["backup_time"], x["table_name"]), reverse=True)
        return items

    def drop_backup_table(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
        *,
        cascade: bool = False,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        _ = (cascade, env)
        sch_in = str(schema_name or "main").strip().strip('"')
        tbl_in = str(table_name or "").strip().strip('"')
        if is_system_schema(sch_in):
            raise ValueError(f"严禁清理系统目录 [{sch_in}] 下的对象")
        if not is_ddl_sync_backup_table(tbl_in):
            raise ValueError(f"安全护栏拦截：[{tbl_in}] 不是结构同步生成的 *_bak_YYYYMMDD_HHMMSS 备份表，禁止清理")

        row = session.query_one(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND lower(name) = lower(?) LIMIT 1",
            (tbl_in,),
        )
        if not row:
            return {
                "dropped": False,
                "already_gone": True,
                "actual_schema": "main",
                "actual_table": tbl_in,
                "executed_sql": "",
            }
        act_tbl = str(row[0])
        if not is_ddl_sync_backup_table(act_tbl):
            raise ValueError(f"安全护栏拦截：目标 [{act_tbl}] 不满足备份表白名单")

        drop_sql = f"DROP TABLE IF EXISTS {self.quote_ident(act_tbl)}"
        session.execute(drop_sql)
        return {
            "dropped": True,
            "already_gone": False,
            "actual_schema": "main",
            "actual_table": act_tbl,
            "executed_sql": drop_sql,
        }
