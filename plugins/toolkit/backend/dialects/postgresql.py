"""PostgreSQL / 人大金仓 PG 模式方言适配器 (dialects/postgresql.py)."""

from __future__ import annotations

import datetime
import hashlib
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..db_session import ManagedDbSession
from ..ddl_sanitizer import (
    build_restore_column_select_expr,
    is_ddl_sync_backup_table,
    is_system_schema,
    make_safe_backup_name,
    parse_ddl_sync_backup_table,
)
from .base import (
    SYSTEM_SCHEMAS,
    ColumnMeta,
    DateFormatKind,
    DayStepAction,
    DialectAdapter,
    DialectCapabilities,
    PartitionInfo,
    PartitionRangeItem,
    TableInspectMeta,
    clean_column_name_input,
    compile_table_rule,
    is_meta_monitor_query,
    is_string_column_type,
    make_short_query,
    format_sampling_label,
    parse_pg_array_text,
    pattern_matches,
    try_parse_boundary_date,
    validate_pid,
)

_PG_RANGE_BOUND_RE = re.compile(r"FOR\s+VALUES\s+FROM\s*\((.+?)\)\s+TO\s*\((.+?)\)", re.IGNORECASE)
_PG_LIST_BOUND_RE = re.compile(r"FOR\s+VALUES\s+IN\s*\((.+?)\)", re.IGNORECASE)


def _make_pg_child_table_name(table_name: str, ymd: str, existing_fq_or_names: Sequence[str]) -> str:
    """生成严格 <= 63 字节且无冲突的 PostgreSQL 声明式子分区表名（避免 NAMEDATALEN 静默截断撞名）."""
    existing_low = set()
    for n in existing_fq_or_names:
        tail = n.split(".", 1)[-1] if "." in n else n
        existing_low.add(tail.lower())

    suffix = f"_p_{ymd}"
    max_prefix = 63 - len(suffix)
    raw = str(table_name or "tbl")
    if len(raw.encode("utf-8")) <= max_prefix and len(raw) <= max_prefix:
        base = f"{raw}{suffix}"
    else:
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:6]
        keep = max(8, max_prefix - 7)
        prefix = raw[:keep]
        while len(prefix.encode("utf-8")) > keep and len(prefix) > 1:
            prefix = prefix[:-1]
        base = f"{prefix}_{digest}{suffix}"

    if base.lower() not in existing_low:
        return base
    for idx in range(1, 1000):
        idx_suf = f"_{idx}"
        cand = f"{base[: 63 - len(idx_suf)]}{idx_suf}"
        if cand.lower() not in existing_low:
            return cand
    raise RuntimeError(f"无法为表 [{table_name}] 生成唯一 PG 子分区名")


def _split_top_level_csv(expr: str) -> List[str]:
    parts: List[str] = []
    buf: List[str] = []
    in_sq = False
    depth = 0
    for ch in expr:
        if ch == "'":
            in_sq = not in_sq
            buf.append(ch)
        elif not in_sq and ch == "(":
            depth += 1
            buf.append(ch)
        elif not in_sq and ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif not in_sq and depth == 0 and ch == ",":
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())
    return parts


class PostgresDialectAdapter(DialectAdapter):
    """PostgreSQL 10+ / 人大金仓 PG 兼容模式方言适配器."""

    @property
    def capabilities(self) -> DialectCapabilities:
        return DialectCapabilities(
            dialect_id="POSTGRESQL",
            display_name="PostgreSQL / Kingbase(PG)",
            identifier_quote='"',
            supports_transactional_ddl=True,
            supports_dml_rollback=True,
            supports_savepoint=True,
            supports_split_partition=False,
            supports_insert_overwrite=False,
            supports_acid_delete=True,
            rowcount_reliable=True,
            default_commit_mode="per_table",
            supports_session_kill=True,
            supports_ddl_extract=True,
            supports_physical_tuning=True,
            notes="支持声明式分区父表、事务级 DDL、SAVEPOINT 外键降级保护与单表原子回滚",
        )

    def probe_runtime_mode(self, session: ManagedDbSession) -> Dict[str, str]:
        self.sql_compatibility = "PG"
        ver = session.probe_scalar("SELECT version()", default="")
        if ver:
            self.server_version = str(ver).strip()
        return {"sql_compatibility": self.sql_compatibility, "server_version": self.server_version}

    def get_current_schema(self, session: ManagedDbSession) -> str:
        if self.default_schema and self.default_schema.lower() != "public":
            return self.default_schema
        cur = session.probe_scalar("SELECT current_schema()", default="")
        if cur:
            return str(cur).strip()
        return self.default_schema or "public"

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
            return f"TIMESTAMP '{d.strftime('%Y-%m-%d')} 00:00:00'"
        if is_string_column_type(col_raw_type):
            return f"'{d.strftime('%Y-%m-%d')}'"
        return f"DATE '{d.strftime('%Y-%m-%d')}'"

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

        # 兼容 PG 10+ 声明式分区父表 (relkind = 'p') 并过滤分区子表 (NOT relispartition)
        # 使用 probe_all 防止 PG < 10 缺少 relispartition 污染事务
        rows = session.probe_all(
            """
            SELECT n.nspname, c.relname, c.relkind
            FROM pg_catalog.pg_class c
            JOIN pg_catalog.pg_namespace n ON c.relnamespace = n.oid
            WHERE c.relkind IN ('r', 'p', 'v', 'm')
              AND NOT COALESCE(c.relispartition, false)
              AND n.nspname NOT LIKE 'pg_temp_%'
              AND n.nspname NOT LIKE 'pg_toast%'
            ORDER BY 1, 2
            """
        )
        if rows is None:
            rows = session.query_all(
                """
                SELECT n.nspname, c.relname, c.relkind
                FROM pg_catalog.pg_class c
                JOIN pg_catalog.pg_namespace n ON c.relnamespace = n.oid
                WHERE c.relkind IN ('r', 'v', 'm')
                  AND n.nspname NOT LIKE 'pg_temp_%'
                  AND n.nspname NOT LIKE 'pg_toast%'
                ORDER BY 1, 2
                """
            )

        explicit_schemas_low = {sp.lower() for sp, _, is_wild in rules if sp and not is_wild}
        matched: List[Tuple[str, str]] = []
        seen: set[Tuple[str, str]] = set()
        for r in rows:
            nsp = str(r[0] or "")
            rel = str(r[1] or "")
            raw_rk = r[2] if len(r) > 2 else "r"
            relkind = (
                raw_rk.decode("ascii", "ignore") if isinstance(raw_rk, (bytes, bytearray)) else str(raw_rk or "r")
            ).lower()
            is_sys_sch = nsp.lower() in SYSTEM_SCHEMAS
            if is_sys_sch and nsp.lower() not in explicit_schemas_low:
                continue
            for sp, tp, is_wild in rules:
                if is_sys_sch and is_wild:
                    continue
                if is_wild and relkind not in ("r", "p"):
                    continue
                eff_esc = True if not is_wild else escape_underscore
                if pattern_matches(nsp, sp, escape_underscore=eff_esc) and pattern_matches(
                    rel, tp, escape_underscore=eff_esc
                ):
                    key = (nsp, rel)
                    if key not in seen:
                        seen.add(key)
                        matched.append(key)
                    break
        matched.sort(key=lambda x: (x[0].lower(), x[1].lower()))
        return matched

    def _has_pg_attr_col(self, session: ManagedDbSession, attr_col: str) -> bool:
        row = session.probe_one(
            """
            SELECT 1
            FROM pg_attribute a
            JOIN pg_class c ON a.attrelid = c.oid
            JOIN pg_namespace n ON c.relnamespace = n.oid
            WHERE n.nspname = 'pg_catalog' AND c.relname = 'pg_attribute' AND a.attname = %s
            """,
            (attr_col,),
        )
        return row is not None

    def inspect_table(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
        date_column: str,
        source_date: datetime.date,
        options: Dict[str, Any],
    ) -> TableInspectMeta:
        meta = TableInspectMeta(schema_name=schema_name, table_name=table_name, sql_compatibility="PG")
        rel_row = session.query_one(
            """
            SELECT c.oid, c.relkind
            FROM pg_class c
            JOIN pg_namespace n ON c.relnamespace = n.oid
            WHERE n.nspname = %s AND c.relname = %s
            """,
            (schema_name, table_name),
        )
        if not rel_row:
            meta.blockers.append(f"物理表 [{schema_name}.{table_name}] 不存在或无访问权限")
            return meta
        rel_oid = int(rel_row[0])
        relkind = str(rel_row[1] or "r").lower()
        if relkind in ("v", "m"):
            meta.object_type = "VIEW"
            meta.blockers.append("目标对象为视图而非物理表，无法写入复制数据")
            return meta
        meta.object_type = "PARTITIONED_TABLE" if relkind == "p" else "TABLE"

        has_gen = self._has_pg_attr_col(session, "attgenerated")
        has_ident = self._has_pg_attr_col(session, "attidentity")
        gen_expr = "COALESCE(a.attgenerated::text, '')" if has_gen else "''"
        ident_expr = "COALESCE(a.attidentity::text, '')" if has_ident else "''"

        col_rows = session.query_all(
            f"""
            SELECT a.attnum, a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
                   {gen_expr} AS attgenerated, {ident_expr} AS attidentity
            FROM pg_attribute a
            WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
            ORDER BY a.attnum
            """,
            (rel_oid,),
        )
        attnum_to_name: Dict[int, str] = {}
        target_col_low = clean_column_name_input(date_column).lower()
        for cr in col_rows:
            attnum = int(cr[0])
            cname = str(cr[1])
            attnum_to_name[attnum] = cname
            cm = ColumnMeta(
                name=cname,
                raw_type=str(cr[2] or ""),
                ordinal=attnum,
                is_nullable=not bool(cr[3]),
                is_generated=bool(str(cr[4] or "").strip()),
                is_identity_always=(str(cr[5] or "").strip().lower() == "a"),
            )
            meta.columns.append(cm)
            if cname.lower() == target_col_low:
                meta.date_column = cm

        if meta.date_column is None:
            meta.blockers.append(f"缺失日期字段 [{date_column}]")
            return meta
        if meta.date_column.is_generated:
            meta.blockers.append(f"日期字段 [{meta.date_column.name}] 为 GENERATED 计算列，不允许显式写入")
            return meta

        # 主键/唯一约束检查
        con_rows = session.probe_all(
            "SELECT conname, contype, conkey::text FROM pg_constraint WHERE conrelid = %s AND contype IN ('p', 'u')",
            (rel_oid,),
        )
        for conname, contype, conkey in con_rows or []:
            key_nums = [int(x) for x in parse_pg_array_text(conkey) if str(x).isdigit()]
            key_names = [attnum_to_name[n] for n in key_nums if n in attnum_to_name]
            if str(contype) == "p":
                meta.pk_columns = key_names
                for cm in meta.columns:
                    if cm.name in key_names:
                        cm.is_primary_key = True
            if key_names and meta.date_column.name not in key_names:
                meta.unique_constraints_missing_date.append(f"{conname}({','.join(key_names)})")
        if meta.unique_constraints_missing_date:
            meta.warnings.append(
                f"主键/唯一约束不含日期列 [{', '.join(meta.unique_constraints_missing_date)}]，跨日复制可能触发唯一键冲突"
            )

        override = str((options or {}).get("date_format_override") or "auto")
        fmt, src_desc, has_time = self.probe_date_format(
            session, schema_name, table_name, meta.date_column, source_date, override=override
        )
        meta.detected_date_format = fmt
        meta.format_detection_source = src_desc
        meta.has_non_midnight_time = has_time
        if has_time:
            meta.warnings.append("日期列包含时间成分，将采用半开区间 [D, D+1) 并保留原时分秒偏移")

        if relkind == "p":
            meta.partition_info = self._inspect_pg_partitions(session, rel_oid, attnum_to_name, meta.date_column.name)
            for cm in meta.columns:
                if cm.name in meta.partition_info.partition_keys:
                    cm.is_partition_key = True
            if meta.partition_info.has_default_partition:
                meta.warnings.append("存在 DEFAULT 默认子分区，新增缺失日期时将安全降级为 DELETE + INSERT 以防挂载冲突")
            if meta.partition_info.has_subpartitions:
                meta.warnings.append("存在二级声明式子分区，清理将安全降级为 DELETE")

        return meta

    def _inspect_pg_partitions(
        self,
        session: ManagedDbSession,
        rel_oid: Any,
        attnum_to_name: Dict[int, str],
        date_col_name: str,
    ) -> PartitionInfo:
        pinfo = PartitionInfo(is_partitioned=True)
        pt = session.probe_one(
            "SELECT partstrat, partattrs::text FROM pg_partitioned_table WHERE partrelid = %s",
            (rel_oid,),
        )
        if not pt:
            return PartitionInfo()

        strat_map = {"r": "range", "l": "list", "h": "hash"}
        pinfo.strategy = strat_map.get(str(pt[0] or "").lower(), "unknown")
        key_nums = [int(x) for x in re.findall(r"\d+", str(pt[1] or "")) if int(x) > 0]
        pinfo.partition_keys = [attnum_to_name[n] for n in key_nums if n in attnum_to_name]
        pinfo.date_col_is_partition_key = (
            len(pinfo.partition_keys) == 1 and pinfo.partition_keys[0].lower() == date_col_name.lower()
        )

        child_rows = session.query_all(
            """
            SELECT cn.nspname, c.relname, c.relkind, pg_get_expr(c.relpartbound, c.oid)
            FROM pg_inherits i
            JOIN pg_class c ON c.oid = i.inhrelid
            JOIN pg_namespace cn ON cn.oid = c.relnamespace
            WHERE i.inhparent = %s
            ORDER BY 1, 2
            """,
            (rel_oid,),
        )
        items: List[PartitionRangeItem] = []
        for cnsp, cname, ckind, bound_expr in child_rows:
            if str(ckind or "").lower() == "p":
                pinfo.has_subpartitions = True
            btext = str(bound_expr or "").strip()
            fq_child = f"{cnsp}.{cname}" if cnsp else str(cname)
            if btext.upper() == "DEFAULT":
                pinfo.has_default_partition = True
                items.append(PartitionRangeItem(name=fq_child, upper_bound_raw="DEFAULT", is_default=True))
                continue
            if pinfo.strategy == "range":
                m = _PG_RANGE_BOUND_RE.search(btext)
                if m:
                    lo_raw = m.group(1).strip()
                    hi_raw = m.group(2).strip()
                    is_max = hi_raw.upper() == "MAXVALUE"
                    lo_date = None if lo_raw.upper() == "MINVALUE" else try_parse_boundary_date(lo_raw)
                    hi_date = None if is_max else try_parse_boundary_date(hi_raw)
                    if is_max:
                        pinfo.has_maxvalue_partition = True
                    items.append(
                        PartitionRangeItem(
                            name=fq_child,
                            upper_bound_raw=hi_raw,
                            lower_bound_date=lo_date,
                            upper_bound_date=hi_date,
                            is_maxvalue=is_max,
                        )
                    )
                else:
                    items.append(PartitionRangeItem(name=fq_child, upper_bound_raw=btext))
            elif pinfo.strategy == "list":
                m = _PG_LIST_BOUND_RE.search(btext)
                vals = _split_top_level_csv(m.group(1)) if m else []
                items.append(PartitionRangeItem(name=fq_child, upper_bound_raw=btext, list_values=vals))
            else:
                items.append(PartitionRangeItem(name=fq_child, upper_bound_raw=btext))

        pinfo.partitions = items
        return pinfo

    def _quote_child_name(self, fq_child: str, default_schema: str) -> str:
        if "." in fq_child:
            s, t = fq_child.split(".", 1)
            return self.format_fq_table(s, t)
        return self.format_fq_table(default_schema, fq_child)

    def _plan_pg_day_cleanup(
        self,
        meta: TableInspectMeta,
        live_part: PartitionInfo,
        target_date: datetime.date,
        options: Dict[str, Any],
    ) -> Tuple[str, List[DayStepAction]]:
        assert meta.date_column is not None
        fq = self.format_fq_table(meta.schema_name, meta.table_name)
        dcol = meta.date_column
        fmt = meta.detected_date_format
        pred = self.format_date_predicate(dcol.name, target_date, fmt, dcol.raw_type)
        del_sql = f"DELETE FROM {fq} WHERE {pred}"

        if (
            not live_part.is_partitioned
            or not bool(options.get("allow_partition_ops", True))
            or live_part.has_subpartitions
            or not live_part.date_col_is_partition_key
            or live_part.strategy not in ("range", "list")
        ):
            return (
                "DELETE",
                [DayStepAction(phase="CLEANUP", action_type="DELETE", sql=del_sql, description="按日 DELETE")],
            )

        nxt = target_date + datetime.timedelta(days=1)

        if live_part.strategy == "range":
            # 查找覆盖 target_date 的非 DEFAULT 子分区
            containing: Optional[PartitionRangeItem] = None
            for p in live_part.partitions:
                if p.is_default:
                    continue
                lo_ok = (p.lower_bound_date is None) or (target_date >= p.lower_bound_date)
                hi_ok = p.is_maxvalue or (p.upper_bound_date is not None and target_date < p.upper_bound_date)
                if lo_ok and hi_ok:
                    containing = p
                    break
            if containing is not None:
                if (not containing.is_maxvalue) and containing.lower_bound_date == target_date and containing.upper_bound_date == nxt:
                    qchild = self._quote_child_name(containing.name, meta.schema_name)
                    return (
                        "TRUNCATE_CHILD",
                        [
                            DayStepAction(
                                phase="CLEANUP",
                                action_type="TRUNCATE_PARTITION",
                                sql=f"TRUNCATE TABLE {qchild}",
                                description=f"精确单日子分区 {containing.name} 截断（遇外键约束自动 SAVEPOINT 降级 DELETE）",
                                use_savepoint=True,
                                fallback_sql=del_sql,
                                fallback_action_type="DELETE",
                            )
                        ],
                    )
                return (
                    "DELETE (粗粒度子分区)",
                    [DayStepAction(phase="CLEANUP", action_type="DELETE", sql=del_sql, description="命中跨日子分区，安全降级 DELETE")],
                )

            # 无匹配显式子分区
            if live_part.has_default_partition:
                return (
                    "DELETE (DEFAULT 分区)",
                    [DayStepAction(phase="CLEANUP", action_type="DELETE", sql=del_sql, description="存在 DEFAULT 子分区，安全降级 DELETE")],
                )
            child_tbl = _make_pg_child_table_name(
                meta.table_name,
                target_date.strftime("%Y%m%d"),
                [p.name for p in live_part.partitions],
            )
            qchild = self.format_fq_table(meta.schema_name, child_tbl)
            lo_lit = self.format_partition_bound_literal(target_date, fmt, dcol.raw_type)
            hi_lit = self.format_partition_bound_literal(nxt, fmt, dcol.raw_type)
            create_sql = (
                f"CREATE TABLE IF NOT EXISTS {qchild} PARTITION OF {fq} "
                f"FOR VALUES FROM ({lo_lit}) TO ({hi_lit})"
            )
            live_part.partitions.append(
                PartitionRangeItem(
                    name=f"{meta.schema_name}.{child_tbl}",
                    lower_bound_date=target_date,
                    upper_bound_date=nxt,
                    upper_bound_raw=hi_lit,
                )
            )
            return (
                "CREATE_PARTITION",
                [
                    DayStepAction(
                        phase="CLEANUP",
                        action_type="CREATE_PARTITION",
                        sql=create_sql,
                        description=f"创建单日声明式子分区 {child_tbl}",
                    )
                ],
            )

        # List 分区
        for p in live_part.partitions:
            if p.is_default:
                continue
            if any(try_parse_boundary_date(v) == target_date for v in p.list_values):
                if len(p.list_values) == 1:
                    qchild = self._quote_child_name(p.name, meta.schema_name)
                    return (
                        "TRUNCATE_CHILD",
                        [
                            DayStepAction(
                                phase="CLEANUP",
                                action_type="TRUNCATE_PARTITION",
                                sql=f"TRUNCATE TABLE {qchild}",
                                description=f"单值 List 子分区 {p.name} 安全截断",
                                use_savepoint=True,
                                fallback_sql=del_sql,
                                fallback_action_type="DELETE",
                            )
                        ],
                    )
                return (
                    "DELETE (多值 List 子分区)",
                    [DayStepAction(phase="CLEANUP", action_type="DELETE", sql=del_sql, description="多值 List 子分区安全降级 DELETE")],
                )

        if live_part.has_default_partition:
            return (
                "DELETE (DEFAULT 分区)",
                [DayStepAction(phase="CLEANUP", action_type="DELETE", sql=del_sql, description="存在 DEFAULT 子分区，安全降级 DELETE")],
            )
        child_tbl = _make_pg_child_table_name(
            meta.table_name,
            target_date.strftime("%Y%m%d"),
            [p.name for p in live_part.partitions],
        )
        qchild = self.format_fq_table(meta.schema_name, child_tbl)
        val_lit = self.format_partition_bound_literal(target_date, fmt, dcol.raw_type)
        create_sql = f"CREATE TABLE IF NOT EXISTS {qchild} PARTITION OF {fq} FOR VALUES IN ({val_lit})"
        live_part.partitions.append(
            PartitionRangeItem(name=f"{meta.schema_name}.{child_tbl}", list_values=[target_date.isoformat()])
        )
        return (
            "CREATE_PARTITION",
            [DayStepAction(phase="CLEANUP", action_type="CREATE_PARTITION", sql=create_sql, description=f"创建 List 子分区 {child_tbl}")],
        )

    def describe_table_strategy(
        self,
        meta: TableInspectMeta,
        target_dates: Sequence[datetime.date],
        options: Dict[str, Any],
    ) -> str:
        if meta.blockers:
            return "阻断（无法执行）"
        p = meta.partition_info
        if not p.is_partitioned:
            return "PG 普通表 (DELETE + INSERT)"
        sim = p.clone()
        tags: List[str] = []
        for d in target_dates[:31]:
            tag, _ = self._plan_pg_day_cleanup(meta, sim, d, options)
            if tag not in tags:
                tags.append(tag)
        return f"PG 声明式 {p.strategy.upper()} 分区 ({' / '.join(tags[:3])})"

    def build_day_steps(
        self,
        meta: TableInspectMeta,
        live_part_info: PartitionInfo,
        source_date: datetime.date,
        target_date: datetime.date,
        options: Dict[str, Any],
    ) -> List[DayStepAction]:
        assert meta.date_column is not None
        fq = self.format_fq_table(meta.schema_name, meta.table_name)
        dcol = meta.date_column
        fmt = meta.detected_date_format
        _, cleanup_steps = self._plan_pg_day_cleanup(meta, live_part_info, target_date, options)

        cols = self.get_insertable_columns(meta)
        col_names_sql = ", ".join(self.quote_ident(c.name) for c in cols)
        select_sql = ", ".join(
            self.format_target_date_select_expr(c.name, source_date, target_date, fmt, c.raw_type)
            if c.name == dcol.name
            else self.quote_ident(c.name)
            for c in cols
        )
        src_pred = self.format_date_predicate(dcol.name, source_date, fmt, dcol.raw_type)
        src_clause = self.format_source_select_clause(src_pred, options)
        sample_lbl = format_sampling_label(options)
        ins_desc = f"从基准日 {source_date.isoformat()} 复制写入 {target_date.isoformat()}"
        if sample_lbl:
            ins_desc = f"{ins_desc}（{sample_lbl}）"
        ins_step = DayStepAction(
            phase="INSERT",
            action_type="INSERT",
            sql=f"INSERT INTO {fq} ({col_names_sql}) SELECT {select_sql} FROM {fq} {src_clause}",
            description=ins_desc,
        )
        return cleanup_steps + [ins_step]

    # ------------------------------------------------------------------
    # PostgreSQL / Kingbase(PG) 会话监听与查杀
    # ------------------------------------------------------------------

    @staticmethod
    def _is_truthy_db_bool(val: Any) -> bool:
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return int(val) != 0
        return str(val or "").strip().lower() in ("t", "true", "1", "yes", "y")

    @staticmethod
    def _classify_kill_error(err_text: str) -> str:
        low = str(err_text or "").lower()
        if any(
            k in low
            for k in ("permission", "superuser", "must be a member", "must be member", "privilege", "权限")
        ):
            return "permission_denied"
        return "error"

    def build_terminate_sql(self, pid: int, *, mode: str = "terminate", coorname: str = "") -> str:
        _ = coorname
        safe_pid = validate_pid(pid)
        fn = "pg_cancel_backend" if str(mode or "terminate").strip().lower() == "cancel" else "pg_terminate_backend"
        return f"SELECT {fn}({safe_pid})"

    def terminate_session(
        self,
        session: ManagedDbSession,
        session_id: str,
        *,
        mode: str = "terminate",
        coorname: str = "",
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        eff_mode = "cancel" if str(mode or "terminate").strip().lower() == "cancel" else "terminate"
        exec_sql = self.build_terminate_sql(validate_pid(session_id), mode=eff_mode, coorname=coorname)
        session.set_autocommit(True)
        try:
            raw_res = session.query_scalar(exec_sql)
            elapsed_ms = int(round((time.perf_counter() - t0) * 1000.0))
            signaled = self._is_truthy_db_bool(raw_res)
            return {
                "ok": True,
                "status": "KILLED" if signaled else "GONE",
                "signaled": signaled,
                "executed_sql": exec_sql,
                "error": "",
                "error_kind": "",
                "elapsed_ms": elapsed_ms,
            }
        except Exception as exc:
            session.reset_idle_transaction()
            elapsed_ms = int(round((time.perf_counter() - t0) * 1000.0))
            err_str = str(exc)
            return {
                "ok": False,
                "status": "FAILED",
                "signaled": False,
                "executed_sql": exec_sql,
                "error": err_str,
                "error_kind": self._classify_kill_error(err_str),
                "elapsed_ms": elapsed_ms,
            }

    def list_active_sessions(
        self,
        session: ManagedDbSession,
        *,
        filters: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        _ = filters
        self_row = session.probe_one("SELECT pg_backend_pid(), current_database()")
        self_pid = int(self_row[0]) if (self_row and self_row[0] is not None) else -1
        self_db = str(self_row[1] or "").strip() if (self_row and len(self_row) > 1) else ""

        rows = session.probe_all(
            """
            SELECT
                pid,
                COALESCE(datname, '') AS datname,
                COALESCE(usename, '') AS usename,
                COALESCE(application_name, '') AS application_name,
                COALESCE(client_addr::text, 'local') AS client_ip,
                COALESCE(state, '') AS state,
                COALESCE(wait_event_type, '') AS wait_event_type,
                COALESCE(wait_event, '') AS wait_event,
                COALESCE(backend_type, 'client backend') AS backend_type,
                COALESCE(pg_blocking_pids(pid)::text, '{}') AS blocking_pids,
                COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - query_start))::integer, 0) AS query_sec,
                COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - xact_start))::integer, 0) AS xact_sec,
                COALESCE(query, '') AS query
            FROM pg_stat_activity
            """
        )
        has_pg10_cols = rows is not None
        if rows is None:
            rows = session.probe_all(
                """
                SELECT
                    pid,
                    COALESCE(datname, '') AS datname,
                    COALESCE(usename, '') AS usename,
                    COALESCE(application_name, '') AS application_name,
                    COALESCE(client_addr::text, 'local') AS client_ip,
                    COALESCE(state, '') AS state,
                    '' AS wait_event_type,
                    '' AS wait_event,
                    'client backend' AS backend_type,
                    '{}' AS blocking_pids,
                    COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - query_start))::integer, 0) AS query_sec,
                    COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - xact_start))::integer, 0) AS xact_sec,
                    COALESCE(query, '') AS query
                FROM pg_stat_activity
                """
            )
        if rows is None:
            raise RuntimeError("无法查询 pg_stat_activity，请确认当前账号具备会话监控权限")

        locks_by_pid: Dict[int, List[Dict[str, Any]]] = {}
        lock_rows = session.probe_all(
            """
            SELECT l.pid, n.nspname, c.relname, l.mode, l.granted
            FROM pg_locks l
            JOIN pg_class c ON l.relation = c.oid
            JOIN pg_namespace n ON c.relnamespace = n.oid
            WHERE l.relation IS NOT NULL
            """
        )
        lock_source = "pg_locks" if lock_rows is not None else "none"
        for lr in lock_rows or ():
            if len(lr) < 5 or lr[0] is None:
                continue
            try:
                l_pid = int(lr[0])
            except Exception:
                continue
            l_sch = str(lr[1] or "").strip()
            l_tbl = str(lr[2] or "").strip()
            locks_by_pid.setdefault(l_pid, []).append(
                {
                    "schema_name": l_sch,
                    "table_name": l_tbl,
                    "fq_name": f"{l_sch}.{l_tbl}" if l_sch else l_tbl,
                    "mode": str(lr[3] or "").strip(),
                    "granted": self._is_truthy_db_bool(lr[4]),
                }
            )

        out: List[Dict[str, Any]] = []
        for r in rows:
            if len(r) < 13 or r[0] is None:
                continue
            try:
                pid = int(r[0])
            except Exception:
                continue
            backend_type = str(r[8] or "client backend").strip().lower()
            if has_pg10_cols and backend_type and backend_type != "client backend":
                continue
            datname = str(r[1] or "").strip()
            usename = str(r[2] or "").strip()
            app_name = str(r[3] or "").strip()
            client_ip = str(r[4] or "local").strip() or "local"
            state = str(r[5] or "").strip()
            wait_type = str(r[6] or "").strip()
            wait_event = str(r[7] or "").strip()
            blocking = [int(x) for x in parse_pg_array_text(r[9]) if str(x).isdigit()]
            query_sec = max(0, int(r[10] or 0))
            xact_sec = max(0, int(r[11] or 0))
            query = str(r[12] or "")

            sess_locks = locks_by_pid.get(pid, [])
            is_waiting = bool(wait_type.lower() == "lock" or blocking or any(not l.get("granted", True) for l in sess_locks))
            is_same_db = (not self_db) or (not datname) or (datname.lower() == self_db.lower())

            out.append(
                {
                    "session_key": f"local:{pid}",
                    "coorname": "",
                    "pid": pid,
                    "datname": datname,
                    "usename": usename,
                    "application_name": app_name,
                    "client_ip": client_ip,
                    "state": state,
                    "waiting": is_waiting,
                    "wait_event": f"{wait_type}:{wait_event}" if (wait_type and wait_event) else (wait_event or wait_type),
                    "query_sec": query_sec,
                    "xact_sec": xact_sec,
                    "duration_sec": max(query_sec, xact_sec if "transaction" in state.lower() else query_sec),
                    "query": query,
                    "short_query": make_short_query(query, 80),
                    "locks": sess_locks,
                    "blocking_pids": blocking,
                    "is_self": pid == self_pid,
                    "is_same_db": is_same_db,
                    "is_meta_query": is_meta_monitor_query(query),
                    "lock_source": lock_source,
                }
            )
        return out

    # ------------------------------------------------------------------
    # PostgreSQL / Kingbase(PG) DDL 结构化提取、目标探查、安全备份与数据回插
    # ------------------------------------------------------------------

    @staticmethod
    def _quote_sql_literal(val: str) -> str:
        return "'" + str(val or "").replace("'", "''") + "'"

    def probe_ddl_env(self, session: ManagedDbSession) -> Dict[str, Any]:
        pg_version = str(
            session.probe_scalar(
                "SELECT setting FROM pg_catalog.pg_settings WHERE name = 'server_version' LIMIT 1",
                default="",
            )
            or ""
        ).strip()
        pg_ver_num_raw = session.probe_scalar(
            "SELECT setting FROM pg_catalog.pg_settings WHERE name = 'server_version_num' LIMIT 1",
            default=0,
        )
        try:
            pg_ver_num = int(str(pg_ver_num_raw or "0").strip())
        except Exception:
            pg_ver_num = 0

        is_dws = bool(
            session.probe_one(
                """
                SELECT 1 FROM pg_catalog.pg_class c
                INNER JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relname = 'pgxc_class' AND n.nspname = 'pg_catalog'
                """
            )
        )
        has_tabledef_func = bool(
            session.probe_one(
                """
                SELECT 1 FROM pg_catalog.pg_proc p
                INNER JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
                WHERE p.proname = 'pg_get_tabledef' AND n.nspname = 'pg_catalog'
                """
            )
        )
        has_relispartition = bool(
            session.probe_one(
                """
                SELECT 1 FROM pg_catalog.pg_attribute a
                INNER JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
                INNER JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'pg_catalog' AND c.relname = 'pg_class'
                  AND a.attname = 'relispartition' AND NOT a.attisdropped
                """
            )
        )
        has_attidentity = self._has_pg_attr_col(session, "attidentity")
        has_attgenerated = self._has_pg_attr_col(session, "attgenerated")
        has_partkeydef = bool(
            session.probe_one(
                """
                SELECT 1 FROM pg_catalog.pg_proc p
                INNER JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
                WHERE p.proname = 'pg_get_partkeydef' AND n.nspname = 'pg_catalog'
                """
            )
        )
        has_jsonb = bool(
            session.probe_one(
                """
                SELECT 1 FROM pg_catalog.pg_type t
                INNER JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace
                WHERE t.typname = 'jsonb' AND n.nspname = 'pg_catalog'
                """
            )
        )
        env_name = (
            "华为 DWS (分布式)"
            if is_dws
            else f"PostgreSQL {pg_version} (原生单机)".strip()
        )
        return {
            "is_dws": is_dws,
            "has_tabledef_func": has_tabledef_func,
            "has_relispartition": has_relispartition,
            "has_attidentity": has_attidentity,
            "has_attgenerated": has_attgenerated,
            "has_partkeydef": has_partkeydef,
            "has_jsonb": has_jsonb,
            "pg_version": pg_version,
            "pg_ver_num": pg_ver_num,
            "env_name": env_name,
        }

    def extract_table_ddl(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
        *,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        eff_env = env or self.probe_ddl_env(session)
        rel_row = session.query_one(
            """
            SELECT c.oid, n.nspname::text, c.relname::text, c.relkind::text,
                   COALESCE(c.relpersistence::text, 'p'), c.reloptions
            FROM pg_catalog.pg_class c
            INNER JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE lower(n.nspname) = lower(%s) AND lower(c.relname) = lower(%s)
            ORDER BY c.oid DESC
            LIMIT 1
            """,
            (schema_name, table_name),
        )
        if not rel_row:
            raise ValueError(f"物理表 [{schema_name}.{table_name}] 不存在或无访问权限")

        table_oid = int(rel_row[0])
        act_schema = str(rel_row[1] or schema_name)
        act_table = str(rel_row[2] or table_name)
        relkind = str(rel_row[3] or "r").lower()
        relpersistence = str(rel_row[4] or "p").lower()
        reloptions = parse_pg_array_text(rel_row[5])

        if relkind in ("v", "m"):
            raise ValueError(f"对象 [{act_schema}.{act_table}] 为视图而非物理表，无法提取建表 DDL")

        ident_expr = "COALESCE(a.attidentity::text, '')" if eff_env.get("has_attidentity") else "''"
        gen_expr = "COALESCE(a.attgenerated::text, '')" if eff_env.get("has_attgenerated") else "''"

        col_rows = session.query_all(
            f"""
            SELECT
                a.attname::text AS attname,
                pg_catalog.format_type(a.atttypid, a.atttypmod) AS full_type,
                a.attnotnull,
                pg_catalog.pg_get_expr(d.adbin, d.adrelid) AS default_val,
                {ident_expr} AS col_identity,
                {gen_expr} AS col_generated,
                CASE
                    WHEN a.attcollation <> 0 AND a.attcollation <> t.typcollation
                    THEN cn.nspname::text || '.' || co.collname::text
                    ELSE NULL
                END AS coll_name,
                EXISTS (
                    SELECT 1
                    FROM pg_catalog.pg_depend dep
                    INNER JOIN pg_catalog.pg_class sc ON sc.oid = dep.objid
                    WHERE dep.refclassid = 'pg_catalog.pg_class'::regclass
                      AND dep.refobjid = a.attrelid
                      AND dep.refobjsubid = a.attnum
                      AND dep.classid = 'pg_catalog.pg_class'::regclass
                      AND dep.deptype = 'a'
                      AND sc.relkind = 'S'
                ) AS is_owned_serial
            FROM pg_catalog.pg_attribute a
            INNER JOIN pg_catalog.pg_type t ON t.oid = a.atttypid
            LEFT JOIN pg_catalog.pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
            LEFT JOIN pg_catalog.pg_collation co ON co.oid = a.attcollation
            LEFT JOIN pg_catalog.pg_namespace cn ON cn.oid = co.collnamespace
            WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
            ORDER BY a.attnum
            """,
            (table_oid,),
        )

        col_lines: List[str] = []
        col_names: List[str] = []
        for cr in col_rows:
            attname = str(cr[0])
            full_type = str(cr[1] or "")
            attnotnull = self._is_truthy_db_bool(cr[2])
            default_val = cr[3]
            col_ident = str(cr[4] or "").strip().lower()
            col_gen = str(cr[5] or "").strip().lower()
            coll_raw = cr[6]
            is_owned_serial = self._is_truthy_db_bool(cr[7])
            col_names.append(attname)
            q_col = self.quote_ident(attname)

            if col_gen == "s":
                line = (
                    f"{q_col} {full_type} GENERATED ALWAYS AS ({default_val}) STORED"
                    + (" NOT NULL" if attnotnull else "")
                )
            elif col_gen == "v":
                line = (
                    f"{q_col} {full_type} GENERATED ALWAYS AS ({default_val}) VIRTUAL"
                    + (" NOT NULL" if attnotnull else "")
                )
            elif col_ident in ("a", "d"):
                ident_kw = "GENERATED ALWAYS AS IDENTITY" if col_ident == "a" else "GENERATED BY DEFAULT AS IDENTITY"
                line = f"{q_col} {full_type} {ident_kw}"
            elif (
                is_owned_serial
                and str(default_val or "").startswith("nextval(")
                and full_type.lower() in ("smallint", "integer", "bigint")
            ):
                serial_t = {"smallint": "smallserial", "integer": "serial", "bigint": "bigserial"}[full_type.lower()]
                line = f"{q_col} {serial_t}" + (" NOT NULL" if attnotnull else "")
            else:
                coll_clause = ""
                if coll_raw:
                    c_str = str(coll_raw)
                    if "." in c_str:
                        cs, cn = c_str.split(".", 1)
                        coll_clause = f" COLLATE {self.quote_ident(cs)}.{self.quote_ident(cn)}"
                    else:
                        coll_clause = f" COLLATE {self.quote_ident(c_str)}"
                def_clause = f" DEFAULT {default_val}" if default_val is not None else ""
                nn_clause = " NOT NULL" if attnotnull else ""
                line = f"{q_col} {full_type}{coll_clause}{def_clause}{nn_clause}"
            col_lines.append("    " + line)

        # 本地非外键约束 (PK / UNIQUE / CHECK / EXCLUDE)
        con_rows = (
            session.probe_all(
                """
                SELECT conname, pg_catalog.pg_get_constraintdef(oid) AS condef
                FROM pg_catalog.pg_constraint
                WHERE conrelid = %s
                  AND contype IN ('p', 'u', 'c', 'x')
                  AND conislocal
                ORDER BY
                    CASE contype WHEN 'p' THEN 1 WHEN 'u' THEN 2 WHEN 'c' THEN 3 WHEN 'x' THEN 4 ELSE 5 END,
                    conname
                """,
                (table_oid,),
            )
            or []
        )
        con_lines: List[str] = []
        for conname, condef in con_rows:
            cleaned_def = re.sub(
                r'\s+USING\s+INDEX\s+TABLESPACE\s+("[^"]+"|[a-zA-Z0-9_\'\.]+)',
                "",
                str(condef or ""),
                flags=re.IGNORECASE,
            )
            cleaned_def = re.sub(
                r'\s+TABLESPACE\s+("[^"]+"|[a-zA-Z0-9_\'\.]+)',
                "",
                cleaned_def,
                flags=re.IGNORECASE,
            )
            con_lines.append(f"    CONSTRAINT {self.quote_ident(str(conname))} {cleaned_def}")

        fq = self.format_fq_table(act_schema, act_table)
        body_lines = col_lines + con_lines
        ddl_head = (
            f"CREATE {'UNLOGGED ' if relpersistence == 'u' else ''}TABLE {fq} (\n"
            + ",\n".join(body_lines)
            + "\n)"
        )
        part_type = "普通表"
        if relkind == "p" and eff_env.get("has_partkeydef"):
            pkdef = session.probe_scalar("SELECT pg_catalog.pg_get_partkeydef(%s)", (table_oid,), default="")
            if pkdef:
                ddl_head += f" PARTITION BY {pkdef}"
            part_type = "分区表"
        if relkind != "p" and reloptions:
            ddl_head += f" WITH ({', '.join(reloptions)})"
        ddl_parts: List[str] = [ddl_head + ";"]

        # 声明式子分区树 (PG 10+)
        if relkind == "p" and eff_env.get("has_relispartition") and eff_env.get("has_partkeydef"):
            part_rows = (
                session.probe_all(
                    """
                    WITH RECURSIVE ptree AS (
                        SELECT
                            c.oid AS part_oid,
                            n.nspname::text AS part_schema,
                            c.relname::text AS part_name,
                            pn.nspname::text AS parent_schema,
                            pc.relname::text AS parent_name,
                            c.relkind::text AS part_relkind,
                            COALESCE(c.relpersistence::text, 'p') AS part_persistence,
                            pg_catalog.pg_get_expr(c.relpartbound, c.oid) AS part_bound,
                            CASE WHEN c.relkind = 'p' THEN pg_catalog.pg_get_partkeydef(c.oid) ELSE NULL END AS sub_partkey,
                            c.reloptions AS part_reloptions,
                            1 AS depth
                        FROM pg_catalog.pg_inherits inh
                        INNER JOIN pg_catalog.pg_class c ON c.oid = inh.inhrelid
                        INNER JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                        INNER JOIN pg_catalog.pg_class pc ON pc.oid = inh.inhparent
                        INNER JOIN pg_catalog.pg_namespace pn ON pn.oid = pc.relnamespace
                        WHERE inh.inhparent = %s
                        UNION ALL
                        SELECT
                            c.oid AS part_oid,
                            n.nspname::text AS part_schema,
                            c.relname::text AS part_name,
                            t.part_schema AS parent_schema,
                            t.part_name AS parent_name,
                            c.relkind::text AS part_relkind,
                            COALESCE(c.relpersistence::text, 'p') AS part_persistence,
                            pg_catalog.pg_get_expr(c.relpartbound, c.oid) AS part_bound,
                            CASE WHEN c.relkind = 'p' THEN pg_catalog.pg_get_partkeydef(c.oid) ELSE NULL END AS sub_partkey,
                            c.reloptions AS part_reloptions,
                            t.depth + 1 AS depth
                        FROM ptree t
                        INNER JOIN pg_catalog.pg_inherits inh ON inh.inhparent = t.part_oid
                        INNER JOIN pg_catalog.pg_class c ON c.oid = inh.inhrelid
                        INNER JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    )
                    SELECT part_oid, part_schema, part_name, parent_schema, parent_name,
                           part_relkind, part_persistence, part_bound, sub_partkey, part_reloptions
                    FROM ptree
                    ORDER BY depth, part_schema, part_name
                    """,
                    (table_oid,),
                )
                or []
            )
            for pr in part_rows:
                p_oid = int(pr[0])
                p_fq = self.format_fq_table(str(pr[1]), str(pr[2]))
                par_fq = self.format_fq_table(str(pr[3]), str(pr[4]))
                p_rk = str(pr[5] or "r").lower()
                p_pers = str(pr[6] or "p").lower()
                p_bound = str(pr[7] or "")
                sub_pk = pr[8]
                p_opts = parse_pg_array_text(pr[9])
                p_sql = (
                    f"CREATE {'UNLOGGED ' if p_pers == 'u' else ''}TABLE {p_fq} "
                    f"PARTITION OF {par_fq} {p_bound}"
                )
                if sub_pk:
                    p_sql += f" PARTITION BY {sub_pk}"
                if p_rk != "p" and p_opts:
                    p_sql += f" WITH ({', '.join(p_opts)})"
                ddl_parts.append(p_sql + ";")

                # 子分区本地索引（不含从父表继承的索引）
                p_idx_rows = (
                    session.probe_all(
                        """
                        SELECT pg_catalog.pg_get_indexdef(i.indexrelid) AS idxdef
                        FROM pg_catalog.pg_index i
                        WHERE i.indrelid = %s
                          AND i.indisvalid
                          AND NOT i.indisprimary
                          AND NOT EXISTS (
                              SELECT 1 FROM pg_catalog.pg_inherits inh
                              WHERE inh.inhrelid = i.indexrelid
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM pg_catalog.pg_constraint c
                              WHERE c.conindid = i.indexrelid AND c.contype IN ('p', 'u', 'x')
                          )
                        ORDER BY i.indexrelid
                        """,
                        (p_oid,),
                    )
                    or []
                )
                for ir in p_idx_rows:
                    idx_clean = re.sub(
                        r'\s+TABLESPACE\s+("[^"]+"|[a-zA-Z0-9_\'\.]+)',
                        "",
                        str(ir[0] or ""),
                        flags=re.IGNORECASE,
                    )
                    if idx_clean:
                        ddl_parts.append(idx_clean + ";")

        # 主表非约束有效索引
        idx_rows = (
            session.probe_all(
                """
                SELECT pg_catalog.pg_get_indexdef(i.indexrelid) AS idxdef
                FROM pg_catalog.pg_index i
                WHERE i.indrelid = %s
                  AND i.indisvalid
                  AND NOT i.indisprimary
                  AND NOT EXISTS (
                      SELECT 1 FROM pg_catalog.pg_constraint c
                      WHERE c.conindid = i.indexrelid AND c.contype IN ('p', 'u', 'x')
                  )
                ORDER BY i.indexrelid
                """,
                (table_oid,),
            )
            or []
        )
        for ir in idx_rows:
            idx_clean = re.sub(
                r'\s+TABLESPACE\s+("[^"]+"|[a-zA-Z0-9_\'\.]+)',
                "",
                str(ir[0] or ""),
                flags=re.IGNORECASE,
            )
            if idx_clean:
                ddl_parts.append(idx_clean + ";")

        # 表注释与列注释
        cmt_rows = (
            session.probe_all(
                """
                SELECT d.objsubid, a.attname, d.description
                FROM pg_catalog.pg_description d
                LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid = d.objoid AND a.attnum = d.objsubid
                WHERE d.objoid = %s
                  AND d.classoid = 'pg_catalog.pg_class'::regclass
                  AND d.description IS NOT NULL
                  AND (d.objsubid = 0 OR (a.attnum IS NOT NULL AND NOT a.attisdropped))
                ORDER BY d.objsubid
                """,
                (table_oid,),
            )
            or []
        )
        for subid, attname, desc in cmt_rows:
            if int(subid or 0) == 0:
                ddl_parts.append(f"COMMENT ON TABLE {fq} IS {self._quote_sql_literal(str(desc))};")
            elif attname:
                ddl_parts.append(
                    f"COMMENT ON COLUMN {fq}.{self.quote_ident(str(attname))} IS {self._quote_sql_literal(str(desc))};"
                )

        # 外键约束（单独输出为 ALTER TABLE 以便 Pass 2 延迟执行）
        fk_rows = (
            session.probe_all(
                """
                SELECT conname, pg_catalog.pg_get_constraintdef(oid) AS condef
                FROM pg_catalog.pg_constraint
                WHERE conrelid = %s AND contype = 'f' AND conislocal
                ORDER BY conname
                """,
                (table_oid,),
            )
            or []
        )
        for conname, condef in fk_rows:
            ddl_parts.append(f"ALTER TABLE {fq} ADD CONSTRAINT {self.quote_ident(str(conname))} {condef};")

        storage_type = "行存(UNLOGGED)" if relpersistence == "u" else "行存(HEAP)"
        return {
            "schema_name": act_schema,
            "table_name": act_table,
            "col_count": len(col_names),
            "storage_type": storage_type,
            "dist_type": "NONE(单机)",
            "part_type": part_type,
            "ddl_content": "\n".join(ddl_parts) + "\n",
            "export_time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "is_partitioned": relkind == "p",
            "has_fk": len(fk_rows) > 0,
            "index_count": len(idx_rows),
            "comment_count": len(cmt_rows),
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
        found_schema = session.probe_scalar(
            """
            SELECT n.nspname::text
            FROM pg_catalog.pg_namespace n
            WHERE lower(n.nspname) = lower(%s)
            ORDER BY n.oid
            LIMIT 1
            """,
            (schema_name,),
            default=None,
        )
        rel_row = session.probe_one(
            """
            SELECT c.oid, n.nspname::text, c.relname::text, c.relkind::text
            FROM pg_catalog.pg_class c
            INNER JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE lower(n.nspname) = lower(%s)
              AND lower(c.relname) = lower(%s)
              AND c.relkind IN ('r', 'p')
            ORDER BY c.oid DESC
            LIMIT 1
            """,
            (schema_name, table_name),
        )
        if not rel_row:
            return {
                "exists": False,
                "schema_exists": found_schema is not None,
                "actual_schema": str(found_schema or schema_name),
                "actual_table": table_name,
                "oid": None,
                "relkind": "r",
                "has_data": False,
                "columns": [],
            }

        target_oid = int(rel_row[0])
        act_schema = str(rel_row[1])
        act_table = str(rel_row[2])
        act_relkind = str(rel_row[3] or "r").lower()
        fq = self.format_fq_table(act_schema, act_table)
        has_data_row = session.probe_one(f"SELECT 1 FROM {fq} LIMIT 1")
        col_rows = (
            session.probe_all(
                """
                SELECT a.attname::text, pg_catalog.format_type(a.atttypid, a.atttypmod)
                FROM pg_catalog.pg_attribute a
                WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
                ORDER BY a.attnum
                """,
                (target_oid,),
            )
            or []
        )
        return {
            "exists": True,
            "schema_exists": True,
            "actual_schema": act_schema,
            "actual_table": act_table,
            "oid": target_oid,
            "relkind": act_relkind,
            "has_data": has_data_row is not None,
            "columns": [{"name": str(r[0]), "raw_type": str(r[1] or "")} for r in col_rows],
        }

    def apply_lock_timeout(self, session: ManagedDbSession, seconds: int = 5) -> str:
        sec = max(1, min(300, int(seconds or 5)))
        sql_pg = f"SET LOCAL lock_timeout = '{sec}s'"
        sql_dws = f"SET LOCAL lockwait_timeout = '{sec}s'"
        try:
            with session.savepoint("sp_lock_timeout"):
                session.execute(sql_pg)
            return sql_pg
        except Exception:
            try:
                with session.savepoint("sp_lockwait_timeout"):
                    session.execute(sql_dws)
                return sql_dws
            except Exception:
                return ""

    def ensure_schema_exists(self, session: ManagedDbSession, schema_name: str) -> Tuple[str, Optional[str]]:
        clean = str(schema_name or self.default_schema or "public").strip()
        found = session.probe_scalar(
            """
            SELECT n.nspname::text
            FROM pg_catalog.pg_namespace n
            WHERE lower(n.nspname) = lower(%s)
            ORDER BY n.oid
            LIMIT 1
            """,
            (clean,),
            default=None,
        )
        if found:
            return (str(found), None)
        sql = f"CREATE SCHEMA {self.quote_ident(clean)}"
        session.execute(sql)
        return (clean, sql)

    def _list_schema_object_names_lower(self, session: ManagedDbSession, schema_name: str) -> set[str]:
        rows = (
            session.probe_all(
                """
                SELECT lower(c.relname::text)
                FROM pg_catalog.pg_class c
                INNER JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE lower(n.nspname) = lower(%s)
                """,
                (schema_name,),
            )
            or []
        )
        return {str(r[0]) for r in rows if r and r[0]}

    def backup_existing_table(
        self,
        session: ManagedDbSession,
        target_info: Dict[str, Any],
        bak_suffix: str,
        *,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        eff_env = env or self.probe_ddl_env(session)
        target_oid = int(target_info["oid"])
        act_schema = str(target_info["actual_schema"])
        act_table = str(target_info["actual_table"])
        act_relkind = str(target_info.get("relkind") or "r").lower()

        schema_names_cache: Dict[str, set[str]] = {
            act_schema.lower(): self._list_schema_object_names_lower(session, act_schema)
        }

        def _get_existing_set(sch: str) -> set[str]:
            key = sch.lower()
            if key not in schema_names_cache:
                schema_names_cache[key] = self._list_schema_object_names_lower(session, sch)
            return schema_names_cache[key]

        executed_sqls: List[str] = []
        renamed_seqs: List[str] = []
        renamed_idxs: List[str] = []
        renamed_parts: List[str] = []

        # 1. 重命名 owned 序列
        seq_rows = (
            session.probe_all(
                """
                SELECT sn.nspname::text, sc.relname::text
                FROM pg_catalog.pg_depend dep
                INNER JOIN pg_catalog.pg_class sc ON sc.oid = dep.objid
                INNER JOIN pg_catalog.pg_namespace sn ON sn.oid = sc.relnamespace
                WHERE dep.refclassid = 'pg_catalog.pg_class'::regclass
                  AND dep.refobjid = %s
                  AND dep.classid = 'pg_catalog.pg_class'::regclass
                  AND dep.deptype IN ('a', 'i')
                  AND sc.relkind = 'S'
                """,
                (target_oid,),
            )
            or []
        )
        for s_sch, s_name in seq_rows:
            bak_seq = make_safe_backup_name(str(s_name), bak_suffix, _get_existing_set(str(s_sch)))
            sql = f"ALTER SEQUENCE {self.format_fq_table(str(s_sch), str(s_name))} RENAME TO {self.quote_ident(bak_seq)}"
            try:
                with session.savepoint("sp_ren_seq"):
                    session.execute(sql)
                executed_sqls.append(sql)
                renamed_seqs.append(bak_seq)
            except Exception:
                pass

        # 2. 重命名主表
        bak_table = make_safe_backup_name(act_table, bak_suffix, _get_existing_set(act_schema))
        ren_tbl_sql = f"ALTER TABLE {self.format_fq_table(act_schema, act_table)} RENAME TO {self.quote_ident(bak_table)}"
        session.execute(ren_tbl_sql)
        executed_sqls.append(ren_tbl_sql)

        # 3. 重命名主表索引
        idx_rows = (
            session.probe_all(
                """
                SELECT n.nspname::text, c.relname::text
                FROM pg_catalog.pg_index i
                INNER JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid
                INNER JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE i.indrelid = %s
                """,
                (target_oid,),
            )
            or []
        )
        for i_sch, i_name in idx_rows:
            bak_idx = make_safe_backup_name(str(i_name), bak_suffix, _get_existing_set(str(i_sch)))
            sql = f"ALTER INDEX {self.format_fq_table(str(i_sch), str(i_name))} RENAME TO {self.quote_ident(bak_idx)}"
            try:
                with session.savepoint("sp_ren_idx"):
                    session.execute(sql)
                executed_sqls.append(sql)
                renamed_idxs.append(bak_idx)
            except Exception:
                pass

        # 4. PG 10+ 声明式分区表：按深度降序重命名全部子分区及其索引
        if act_relkind == "p" and eff_env.get("has_relispartition"):
            part_rows = (
                session.probe_all(
                    """
                    WITH RECURSIVE ptree AS (
                        SELECT c.oid AS part_oid, n.nspname::text AS part_schema, c.relname::text AS part_name, 1 AS depth
                        FROM pg_catalog.pg_inherits inh
                        INNER JOIN pg_catalog.pg_class c ON c.oid = inh.inhrelid
                        INNER JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                        WHERE inh.inhparent = %s
                        UNION ALL
                        SELECT c.oid AS part_oid, n.nspname::text AS part_schema, c.relname::text AS part_name, t.depth + 1 AS depth
                        FROM ptree t
                        INNER JOIN pg_catalog.pg_inherits inh ON inh.inhparent = t.part_oid
                        INNER JOIN pg_catalog.pg_class c ON c.oid = inh.inhrelid
                        INNER JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    )
                    SELECT part_oid, part_schema, part_name FROM ptree ORDER BY depth DESC, part_schema, part_name
                    """,
                    (target_oid,),
                )
                or []
            )
            for p_oid, p_sch, p_name in part_rows:
                p_idx_rows = (
                    session.probe_all(
                        """
                        SELECT n.nspname::text, c.relname::text
                        FROM pg_catalog.pg_index i
                        INNER JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid
                        INNER JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                        WHERE i.indrelid = %s
                        """,
                        (int(p_oid),),
                    )
                    or []
                )
                for pi_sch, pi_name in p_idx_rows:
                    bak_pidx = make_safe_backup_name(str(pi_name), bak_suffix, _get_existing_set(str(pi_sch)))
                    sql = f"ALTER INDEX {self.format_fq_table(str(pi_sch), str(pi_name))} RENAME TO {self.quote_ident(bak_pidx)}"
                    try:
                        with session.savepoint("sp_ren_pidx"):
                            session.execute(sql)
                        executed_sqls.append(sql)
                        renamed_idxs.append(bak_pidx)
                    except Exception:
                        pass

                bak_part = make_safe_backup_name(str(p_name), bak_suffix, _get_existing_set(str(p_sch)))
                p_sql = f"ALTER TABLE {self.format_fq_table(str(p_sch), str(p_name))} RENAME TO {self.quote_ident(bak_part)}"
                session.execute(p_sql)
                executed_sqls.append(p_sql)
                renamed_parts.append(bak_part)

        return {
            "backup_schema": act_schema,
            "backup_table_name": bak_table,
            "backup_full_name": self.format_fq_table(act_schema, bak_table),
            "backup_oid": target_oid,
            "executed_sqls": executed_sqls,
            "renamed_sequences": renamed_seqs,
            "renamed_indexes": renamed_idxs,
            "renamed_partitions": renamed_parts,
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
        eff_env = env or self.probe_ddl_env(session)
        new_row = session.query_one(
            """
            SELECT c.oid, n.nspname::text, c.relname::text
            FROM pg_catalog.pg_class c
            INNER JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE lower(n.nspname) = lower(%s) AND lower(c.relname) = lower(%s)
              AND c.relkind IN ('r', 'p')
            ORDER BY c.oid DESC
            LIMIT 1
            """,
            (new_schema, new_table),
        )
        bak_row = session.query_one(
            """
            SELECT c.oid, n.nspname::text, c.relname::text
            FROM pg_catalog.pg_class c
            INNER JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE lower(n.nspname) = lower(%s) AND lower(c.relname) = lower(%s)
              AND c.relkind IN ('r', 'p')
            ORDER BY c.oid DESC
            LIMIT 1
            """,
            (bak_schema, bak_table),
        )
        if not new_row or not bak_row:
            raise RuntimeError(f"无法定位新建表 [{new_schema}.{new_table}] 或备份表 [{bak_schema}.{bak_table}]")

        new_oid = int(new_row[0])
        bak_oid = int(bak_row[0])
        new_fq = self.format_fq_table(str(new_row[1]), str(new_row[2]))
        bak_fq = self.format_fq_table(str(bak_row[1]), str(bak_row[2]))

        ident_expr = "COALESCE(n_attr.attidentity::text, '')" if eff_env.get("has_attidentity") else "''"
        gen_expr = "COALESCE(n_attr.attgenerated::text, '')" if eff_env.get("has_attgenerated") else "''"

        map_rows = session.query_all(
            f"""
            SELECT
                n_attr.attname::text AS new_col_name,
                o_attr.attname::text AS old_col_name,
                pg_catalog.format_type(n_attr.atttypid, n_attr.atttypmod) AS new_type,
                pg_catalog.format_type(o_attr.atttypid, o_attr.atttypmod) AS old_type,
                {ident_expr} AS new_col_identity,
                {gen_expr} AS new_col_generated
            FROM pg_catalog.pg_attribute n_attr
            INNER JOIN pg_catalog.pg_attribute o_attr
                ON lower(n_attr.attname) = lower(o_attr.attname)
            WHERE n_attr.attrelid = %s
              AND o_attr.attrelid = %s
              AND n_attr.attnum > 0 AND NOT n_attr.attisdropped
              AND o_attr.attnum > 0 AND NOT o_attr.attisdropped
            ORDER BY n_attr.attnum
            """,
            (new_oid, bak_oid),
        )

        ins_cols: List[str] = []
        sel_exprs: List[str] = []
        type_cast_cols: List[str] = []
        has_always_ident = False

        for mr in map_rows:
            n_col = str(mr[0])
            o_col = str(mr[1])
            n_type = str(mr[2] or "")
            o_type = str(mr[3] or "")
            n_ident = str(mr[4] or "").strip().lower()
            n_gen = str(mr[5] or "").strip().lower()
            if n_gen:
                continue
            if n_ident == "a":
                has_always_ident = True
            ins_cols.append(self.quote_ident(n_col))
            expr, changed = build_restore_column_select_expr(
                o_col,
                o_type,
                n_type,
                target_dialect=self.capabilities.dialect_id,
                quote_fn=self.quote_ident,
            )
            sel_exprs.append(expr)
            if changed:
                type_cast_cols.append(f"{n_col}({o_type}→{n_type})")

        if not ins_cols:
            return {
                "restored_rows": 0,
                "common_col_count": 0,
                "type_cast_cols": [],
                "resynced_sequences": [],
                "executed_sqls": [],
            }

        overriding = "OVERRIDING SYSTEM VALUE " if has_always_ident else ""
        insert_sql = (
            f"INSERT INTO {new_fq} ({', '.join(ins_cols)}) "
            f"{overriding}SELECT {', '.join(sel_exprs)} FROM {bak_fq}"
        )
        res = session.execute(insert_sql)
        restored_rows = max(0, int(res.rowcount or 0))
        executed_sqls: List[str] = [insert_sql]

        # 序列自动重同步 (pg_get_serial_sequence + setval)
        resynced_seqs: List[str] = []
        all_new_cols = (
            session.probe_all(
                """
                SELECT a.attname::text
                FROM pg_catalog.pg_attribute a
                WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
                ORDER BY a.attnum
                """,
                (new_oid,),
            )
            or []
        )
        for cr in all_new_cols:
            cname = str(cr[0])
            seq_name = session.probe_scalar(
                "SELECT pg_catalog.pg_get_serial_sequence(%s, %s)",
                (new_fq, cname),
                default=None,
            )
            if not seq_name:
                continue
            max_val = session.probe_scalar(
                f"SELECT max({self.quote_ident(cname)})::bigint FROM {new_fq}",
                default=None,
            )
            if max_val is not None:
                try:
                    val_int = int(max_val)
                    setval_sql = f"SELECT pg_catalog.setval({self._quote_sql_literal(str(seq_name))}, {val_int}, true)"
                    with session.savepoint("sp_setval"):
                        session.execute(setval_sql)
                    executed_sqls.append(setval_sql)
                    resynced_seqs.append(f"{seq_name}={val_int}")
                except Exception:
                    pass

        return {
            "restored_rows": restored_rows,
            "common_col_count": len(ins_cols),
            "type_cast_cols": type_cast_cols,
            "resynced_sequences": resynced_seqs,
            "executed_sqls": executed_sqls,
        }

    def list_backup_tables(
        self,
        session: ManagedDbSession,
        *,
        schema_filter: str = "",
        env: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        eff_env = env or self.probe_ddl_env(session)
        part_clause = "AND NOT c.relispartition" if eff_env.get("has_relispartition") else ""
        sch_clean = str(schema_filter or "").strip().strip('"')
        where_extra = "AND lower(n.nspname) = lower(%s)" if sch_clean else ""
        params: Tuple[Any, ...] = (sch_clean,) if sch_clean else ()

        sql_with_size = f"""
            SELECT n.nspname::text,
                   c.relname::text,
                   c.relkind::text,
                   GREATEST(0, COALESCE(c.reltuples, 0))::bigint,
                   COALESCE(pg_catalog.pg_total_relation_size(c.oid), 0)::bigint
            FROM pg_catalog.pg_class c
            INNER JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p')
              {part_clause}
              AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'cstore', 'dbe_perf')
              AND n.nspname NOT LIKE 'pg_toast%%'
              AND n.nspname NOT LIKE 'pg_temp%%'
              AND c.relname LIKE '%%\\_bak\\_%%' ESCAPE '\\'
              {where_extra}
            ORDER BY n.nspname, c.relname
        """
        rows = session.probe_all(sql_with_size, params)
        if rows is None:
            sql_no_size = f"""
                SELECT n.nspname::text,
                       c.relname::text,
                       c.relkind::text,
                       GREATEST(0, COALESCE(c.reltuples, 0))::bigint,
                       0::bigint
                FROM pg_catalog.pg_class c
                INNER JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                WHERE c.relkind IN ('r', 'p')
                  {part_clause}
                  AND n.nspname NOT IN ('pg_catalog', 'information_schema', 'cstore', 'dbe_perf')
                  AND n.nspname NOT LIKE 'pg_toast%%'
                  AND n.nspname NOT LIKE 'pg_temp%%'
                  AND c.relname LIKE '%%\\_bak\\_%%' ESCAPE '\\'
                  {where_extra}
                ORDER BY n.nspname, c.relname
            """
            rows = session.probe_all(sql_no_size, params) or []

        items: List[Dict[str, Any]] = []
        for r in rows:
            sch = str(r[0] or "")
            tbl = str(r[1] or "")
            if is_system_schema(sch):
                continue
            parsed = parse_ddl_sync_backup_table(tbl)
            if not parsed:
                continue
            items.append(
                {
                    "schema_name": sch,
                    "table_name": tbl,
                    "fq_name": f"{sch}.{tbl}" if sch else tbl,
                    "backup_time": parsed["backup_time"],
                    "base_hint": parsed["base_hint"],
                    "row_count_est": max(0, int(r[3] or 0)),
                    "size_bytes": max(0, int(r[4] or 0)),
                    "is_partitioned": str(r[2] or "").lower() == "p",
                    "exists": True,
                }
            )
        items.sort(key=lambda x: (x["backup_time"], x["schema_name"], x["table_name"]), reverse=True)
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
        _ = env
        sch_in = str(schema_name or "").strip().strip('"')
        tbl_in = str(table_name or "").strip().strip('"')
        if is_system_schema(sch_in):
            raise ValueError(f"严禁清理系统目录 [{sch_in}] 下的对象")
        if not is_ddl_sync_backup_table(tbl_in):
            raise ValueError(f"安全护栏拦截：[{tbl_in}] 不是结构同步生成的 *_bak_YYYYMMDD_HHMMSS 备份表，禁止清理")

        eff_sch = sch_in or self.get_current_schema(session) or self.default_schema or "public"
        row = session.probe_one(
            """
            SELECT n.nspname::text, c.relname::text
            FROM pg_catalog.pg_class c
            INNER JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE lower(n.nspname) = lower(%s)
              AND lower(c.relname) = lower(%s)
              AND c.relkind IN ('r', 'p')
            ORDER BY (n.nspname = %s AND c.relname = %s) DESC
            LIMIT 1
            """,
            (eff_sch, tbl_in, eff_sch, tbl_in),
        )
        if not row:
            return {
                "dropped": False,
                "already_gone": True,
                "actual_schema": eff_sch,
                "actual_table": tbl_in,
                "executed_sql": "",
            }
        act_sch, act_tbl = str(row[0]), str(row[1])
        if is_system_schema(act_sch) or not is_ddl_sync_backup_table(act_tbl):
            raise ValueError(f"安全护栏拦截：目标 [{act_sch}.{act_tbl}] 不满足备份表白名单")

        fq = self.format_fq_table(act_sch, act_tbl)
        drop_sql = f"DROP TABLE IF EXISTS {fq}{' CASCADE' if cascade else ''}"
        session.execute(drop_sql)
        return {
            "dropped": True,
            "already_gone": False,
            "actual_schema": act_sch,
            "actual_table": act_tbl,
            "executed_sql": drop_sql,
        }
