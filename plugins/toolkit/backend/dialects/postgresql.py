"""PostgreSQL / 人大金仓 PG 模式方言适配器 (dialects/postgresql.py)."""

from __future__ import annotations

import datetime
import hashlib
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..db_session import ManagedDbSession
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
    compile_table_rule,
    is_meta_monitor_query,
    is_string_column_type,
    make_short_query,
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
            FROM pg_class c
            JOIN pg_namespace n ON c.relnamespace = n.oid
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
                FROM pg_class c
                JOIN pg_namespace n ON c.relnamespace = n.oid
                WHERE c.relkind IN ('r', 'v', 'm')
                  AND n.nspname NOT LIKE 'pg_temp_%'
                  AND n.nspname NOT LIKE 'pg_toast%'
                ORDER BY 1, 2
                """
            )

        matched: List[Tuple[str, str]] = []
        seen: set[Tuple[str, str]] = set()
        for r in rows:
            nsp = str(r[0] or "")
            rel = str(r[1] or "")
            relkind = str(r[2] or "r").lower() if len(r) > 2 else "r"
            if nsp.lower() in SYSTEM_SCHEMAS:
                continue
            for sp, tp, is_wild in rules:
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
        target_col_low = str(date_column or "").strip().lower()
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
        ins_step = DayStepAction(
            phase="INSERT",
            action_type="INSERT",
            sql=f"INSERT INTO {fq} ({col_names_sql}) SELECT {select_sql} FROM {fq} WHERE {src_pred}",
            description=f"从基准日 {source_date.isoformat()} 复制写入 {target_date.isoformat()}",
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
