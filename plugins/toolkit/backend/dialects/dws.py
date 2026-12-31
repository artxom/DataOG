"""华为 GaussDB(DWS) / openGauss 方言适配器 (dialects/dws.py).

核心特性：
- 自动探测 `sql_compatibility`（兼容 ORA / PG / TD 模式），对 ORA 模式带时分秒的 DATE 启用半开区间与时间偏移保留；
- 修复原存储过程 `character(8)` 截断缺陷，支持 CHAR(8)/VARCHAR/INT/NUMERIC/DATE/TIMESTAMP 全类型；
- 精确解析 `pg_partition` 上下界与全局分区索引 (GPI)，支持 `TRUNCATE PARTITION`、`ADD PARTITION` 与
  针对 `MAXVALUE` / 历史空洞分区的 `SPLIT PARTITION`（含多日连跑边界演进与 `UPDATE GLOBAL INDEX`）；
- 对 Interval / List / Hash / 二级分区 / 粗粒度月年分区做精准分支或自动安全降级为 `DELETE`。
"""

from __future__ import annotations

import datetime
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..db_session import ManagedDbSession
from .postgresql import PostgresDialectAdapter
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
    format_sampling_label,
    is_meta_monitor_query,
    is_string_column_type,
    make_short_query,
    parse_pg_array_text,
    pattern_matches,
    try_parse_boundary_date,
    validate_node_name,
    validate_pid,
)


def _is_coarse_calendar_span(low: Optional[datetime.date], high: Optional[datetime.date]) -> bool:
    """判断 [low, high) 是否为标准按月/按季/按年分区（默认不主动拆碎月/年分区，除非用户选择 always_split）."""
    if low is None or high is None:
        return False
    span = (high - low).days
    if span < 28:
        return False
    return low.day == 1 and high.day == 1


def _unique_partition_name(base: str, existing: set[str], forbidden: Optional[set[str]] = None) -> str:
    """生成不与现有分区名及本次分裂目标冲突的合法 DWS 分区名."""
    bad = {x.lower() for x in existing}
    if forbidden:
        bad.update(x.lower() for x in forbidden)
    clean = re.sub(r"[^a-zA-Z0-9_]", "_", base).lower()[:58]
    if not clean or not clean[0].isalpha():
        clean = "p_" + clean
    if clean not in bad:
        existing.add(clean)
        return clean
    for idx in range(1, 1000):
        cand = f"{clean}_{idx}"
        if cand not in bad:
            existing.add(cand)
            return cand
    raise RuntimeError(f"无法为分区基础名 [{base}] 分配唯一分区名")


class DwsDialectAdapter(DialectAdapter):
    """华为 GaussDB(DWS) / openGauss 适配器."""

    @property
    def capabilities(self) -> DialectCapabilities:
        compat_tag = f" ({self.sql_compatibility} 模式)" if self.sql_compatibility else ""
        return DialectCapabilities(
            dialect_id="DWS",
            display_name=f"华为 DWS / GaussDB{compat_tag}",
            identifier_quote='"',
            supports_transactional_ddl=True,
            supports_dml_rollback=True,
            supports_savepoint=True,
            supports_split_partition=True,
            supports_insert_overwrite=False,
            supports_acid_delete=True,
            rowcount_reliable=True,
            default_commit_mode="per_table",
            supports_session_kill=True,
            supports_ddl_extract=True,
            supports_physical_tuning=True,
            notes="支持事务级 DDL、单表原子回滚、精确单日 TRUNCATE/ADD 及 MAXVALUE/空洞 SPLIT PARTITION",
        )

    def probe_runtime_mode(self, session: ManagedDbSession) -> Dict[str, str]:
        compat = session.probe_scalar("SHOW sql_compatibility", default="")
        if compat:
            self.sql_compatibility = str(compat).strip().upper()
        elif not self.sql_compatibility:
            self.sql_compatibility = "ORA"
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
        rt = str(col_raw_type or "").strip()
        if fmt == DateFormatKind.YYYYMMDD:
            return f"'{d.strftime('%Y%m%d')}'"
        if fmt == DateFormatKind.YYYY_MM_DD:
            return f"'{d.strftime('%Y-%m-%d')}'"
        if fmt == DateFormatKind.YYYY_SLASH_MM_DD:
            return f"'{d.strftime('%Y/%m/%d')}'"
        if fmt == DateFormatKind.INT_YYYYMMDD:
            return d.strftime("%Y%m%d")
        if fmt == DateFormatKind.TIMESTAMP_RANGE:
            if is_string_column_type(rt):
                return f"'{d.strftime('%Y-%m-%d')} 00:00:00'"
            return f"TIMESTAMP '{d.strftime('%Y-%m-%d')} 00:00:00'"
        # DATE 类型：ORA 兼容模式下使用 TO_DATE 兼容性最佳，PG 模式下使用 ::date
        if is_string_column_type(rt):
            return f"'{d.strftime('%Y-%m-%d')}'"
        if self.sql_compatibility == "ORA":
            return f"TO_DATE('{d.strftime('%Y-%m-%d')}', 'YYYY-MM-DD')"
        if rt and "date" in rt.lower():
            return f"'{d.strftime('%Y-%m-%d')}'::date"
        return f"DATE '{d.strftime('%Y-%m-%d')}'"

    def format_partition_bound_literal(self, d: datetime.date, fmt: DateFormatKind, col_raw_type: str = "") -> str:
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
        if self.sql_compatibility == "ORA":
            return f"TO_DATE('{d.strftime('%Y-%m-%d')}', 'YYYY-MM-DD')"
        return f"'{d.strftime('%Y-%m-%d')}'"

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
            expr = f"({qcol} {sign} INTERVAL '{abs(delta_days)} days')"
            # 若原列是 ORA DATE，显式转回原类型以防类型不匹配
            if col_raw_type and "date" in col_raw_type.lower() and "timestamp" not in col_raw_type.lower():
                return f"CAST({expr} AS DATE)"
            return expr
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
                # 通配符仅匹配物理表（含分区父表）；显式精确点名的视图仍纳入以便预检显式标红阻断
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
        meta = TableInspectMeta(
            schema_name=schema_name,
            table_name=table_name,
            sql_compatibility=self.sql_compatibility,
        )
        # 1. 查询物理表 OID 与存储形态（行存/列存）
        rel_row = session.query_one(
            """
            SELECT c.oid, c.relkind, COALESCE(array_to_string(c.reloptions, ','), '')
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
        relopts = str(rel_row[2] or "").lower()
        if relkind in ("v", "m"):
            meta.object_type = "VIEW"
            meta.blockers.append("目标对象为视图而非物理表，无法写入复制数据")
            return meta
        meta.storage_engine = "COLUMN_STORE" if "orientation=column" in relopts else "ROW_STORE"

        # 2. 探测列清单（安全兼容低版本 DWS 缺失 attgenerated / attidentity）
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
            meta.blockers.append(f"日期字段 [{meta.date_column.name}] 为计算生成列，不允许显式写入")
            return meta

        # 3. 探测主键与唯一约束（判断是否包含日期列，提前告警主键冲突风险）
        con_rows = session.probe_all(
            """
            SELECT conname, contype, conkey::text
            FROM pg_constraint
            WHERE conrelid = %s AND contype IN ('p', 'u')
            """,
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
                f"主键/唯一约束不含日期列 [{', '.join(meta.unique_constraints_missing_date)}]，跨日复制可能触发主键/唯一键冲突"
            )

        # 4. 探测日期格式（含 ORA DATE 非零时分秒探针与 CHAR(8) 精确识别）
        override = str((options or {}).get("date_format_override") or "auto")
        fmt, src_desc, has_time = self.probe_date_format(
            session, schema_name, table_name, meta.date_column, source_date, override=override
        )
        meta.detected_date_format = fmt
        meta.format_detection_source = src_desc
        meta.has_non_midnight_time = has_time
        if has_time:
            meta.warnings.append(
                "检测到日期列包含时分秒成分（TIMESTAMP / ORA-DATE），将采用半开区间 [D, D+1) 筛选并按天数偏移保留原时分秒"
            )

        # 5. 探测 DWS pg_partition 元数据与全局分区索引
        meta.partition_info = self._inspect_dws_partitions(session, rel_oid, attnum_to_name, meta.date_column.name)
        if meta.partition_info.is_partitioned:
            for cm in meta.columns:
                if cm.name in meta.partition_info.partition_keys:
                    cm.is_partition_key = True
            if meta.partition_info.has_global_index:
                meta.warnings.append("检测到全局分区索引 (GPI)，执行分区 DDL 时将自动附加 UPDATE GLOBAL INDEX")
            if meta.storage_engine == "COLUMN_STORE" and meta.partition_info.has_maxvalue_partition:
                meta.warnings.append("列存表含 MAXVALUE 分区，执行 SPLIT PARTITION 会重组列存 CU 并持表锁，建议避开高峰期")
            if meta.partition_info.has_subpartitions:
                meta.warnings.append("表存在二级分区，分区清理将安全降级为 DELETE")
            elif len(meta.partition_info.partition_keys) > 1:
                meta.warnings.append("表为多列组合分区，分区清理将安全降级为 DELETE")
            elif meta.partition_info.is_partitioned and not meta.partition_info.date_col_is_partition_key:
                meta.warnings.append(
                    f"表分区键为 [{','.join(meta.partition_info.partition_keys)}] 而非日期列 [{meta.date_column.name}]，将安全降级为 DELETE"
                )

        return meta

    def _inspect_dws_partitions(
        self,
        session: ManagedDbSession,
        rel_oid: Any,
        attnum_to_name: Dict[int, str],
        date_col_name: str,
    ) -> PartitionInfo:
        pinfo = PartitionInfo()
        r_row = session.probe_one(
            """
            SELECT partstrategy, partkey::text
            FROM pg_partition
            WHERE parentid = %s AND parttype = 'r'
            LIMIT 1
            """,
            (rel_oid,),
        )
        if not r_row:
            return pinfo

        pstrat_raw = str(r_row[0] or "").strip().lower()
        strat_map = {"r": "range", "i": "interval", "l": "list", "h": "hash", "v": "value"}
        pinfo.is_partitioned = True
        pinfo.strategy = strat_map.get(pstrat_raw, pstrat_raw or "unknown")

        raw_partkey = r_row[1]
        if isinstance(raw_partkey, str):
            key_nums = [int(x) for x in re.findall(r"\d+", raw_partkey)]
        elif isinstance(raw_partkey, (list, tuple)):
            key_nums = [int(x) for x in raw_partkey]
        else:
            key_nums = []
        pinfo.partition_keys = [attnum_to_name[n] for n in key_nums if n in attnum_to_name]
        pinfo.date_col_is_partition_key = (
            len(pinfo.partition_keys) == 1 and pinfo.partition_keys[0].lower() == date_col_name.lower()
        )

        # 探测二级分区
        sub_cnt = session.probe_scalar(
            """
            SELECT count(1)
            FROM pg_partition s
            JOIN pg_partition p ON s.parentid = p.oid
            WHERE p.parentid = %s AND p.parttype = 'p' AND s.parttype = 's'
            """,
            (rel_oid,),
            default=0,
        )
        pinfo.has_subpartitions = int(sub_cnt or 0) > 0

        # 探测全局分区索引 (GPI)
        gpi_cnt = session.probe_scalar(
            """
            SELECT count(1)
            FROM pg_index i
            JOIN pg_class ic ON i.indexrelid = ic.oid
            WHERE i.indrelid = %s AND ic.relkind = 'I'
            """,
            (rel_oid,),
            default=0,
        )
        pinfo.has_global_index = int(gpi_cnt or 0) > 0

        # 读取全部一级分区及 boundaries
        part_rows = (
            session.probe_all(
                """
                SELECT relname, boundaries::text
                FROM pg_partition
                WHERE parentid = %s AND parttype = 'p'
                """,
                (rel_oid,),
            )
            or []
        )

        items: List[PartitionRangeItem] = []
        for pname, bounds_raw in part_rows:
            b_list = parse_pg_array_text(bounds_raw)
            if pinfo.strategy in ("range", "interval"):
                b_str = b_list[0] if b_list else ""
                is_max = b_str.strip().upper() == "MAXVALUE"
                b_date = None if is_max else try_parse_boundary_date(b_str)
                if is_max:
                    pinfo.has_maxvalue_partition = True
                items.append(
                    PartitionRangeItem(
                        name=str(pname),
                        upper_bound_raw=b_str,
                        upper_bound_date=b_date,
                        is_maxvalue=is_max,
                    )
                )
            elif pinfo.strategy == "list":
                is_def = any(v.strip().upper() == "DEFAULT" for v in b_list)
                if is_def:
                    pinfo.has_default_partition = True
                items.append(
                    PartitionRangeItem(
                        name=str(pname),
                        upper_bound_raw=",".join(b_list),
                        is_default=is_def,
                        list_values=b_list,
                    )
                )
            else:
                items.append(PartitionRangeItem(name=str(pname), upper_bound_raw=",".join(b_list)))

        # Range / Interval 分区按上界日期严格升序排列（MAXVALUE 置末尾），并回填相邻下界
        if pinfo.strategy in ("range", "interval") and items:
            items.sort(
                key=lambda x: (
                    1 if x.is_maxvalue else 0,
                    x.upper_bound_date or datetime.date.max,
                    x.name,
                )
            )
            prev_upper: Optional[datetime.date] = None
            for it in items:
                it.lower_bound_date = prev_upper
                if not it.is_maxvalue and it.upper_bound_date is not None:
                    prev_upper = it.upper_bound_date
        pinfo.partitions = items
        return pinfo

    def _plan_range_day_partition(
        self,
        meta: TableInspectMeta,
        live_part: PartitionInfo,
        target_date: datetime.date,
        options: Dict[str, Any],
    ) -> Tuple[str, List[DayStepAction]]:
        """分析 DWS Range/Interval 单日分区动作，返回 (action_summary, cleanup_steps) 并原地更新 live_part."""
        fq = self.format_fq_table(meta.schema_name, meta.table_name)
        assert meta.date_column is not None
        dcol = meta.date_column
        fmt = meta.detected_date_format
        allow_part = bool(options.get("allow_partition_ops", True))
        split_mode = str(options.get("split_partition_mode") or "auto_maxvalue_and_gap").lower()
        use_gpi = bool(options.get("update_global_index", True)) and live_part.has_global_index
        gpi_clause = " UPDATE GLOBAL INDEX" if use_gpi else ""

        def _fallback_delete(reason: str) -> Tuple[str, List[DayStepAction]]:
            pred = self.format_date_predicate(dcol.name, target_date, fmt, dcol.raw_type)
            return (
                f"DELETE ({reason})",
                [
                    DayStepAction(
                        phase="CLEANUP",
                        action_type="DELETE",
                        sql=f"DELETE FROM {fq} WHERE {pred}",
                        description=f"{reason}，安全降级为按日 DELETE",
                    )
                ],
            )

        if not allow_part:
            return _fallback_delete("已关闭分区 DDL 选项")
        if live_part.has_subpartitions or not live_part.date_col_is_partition_key:
            return _fallback_delete("二级分区或非日期单键分区")

        # 检查是否所有非 MAXVALUE 分区边界都成功解析为日期（否则无法证明单日安全）
        if any((not p.is_maxvalue and p.upper_bound_date is None) for p in live_part.partitions):
            return _fallback_delete("存在无法解析的分区边界")

        nxt_date = target_date + datetime.timedelta(days=1)
        existing_names = {p.name for p in live_part.partitions}

        # 定位包含 target_date 的分区 P_idx（满足 target_date < U）
        found_idx: Optional[int] = None
        for idx, p in enumerate(live_part.partitions):
            if p.is_maxvalue or (p.upper_bound_date is not None and target_date < p.upper_bound_date):
                found_idx = idx
                break

        # 情况 A：目标日超出所有现有分区（且无 MAXVALUE）
        if found_idx is None:
            if live_part.strategy == "interval":
                # Interval 分区由 INSERT 自动创建，严禁手动 ADD PARTITION
                return ("INTERVAL_AUTO_ADD", [])
            if live_part.strategy == "range":
                last_upper = live_part.partitions[-1].upper_bound_date if live_part.partitions else None
                p_name = _unique_partition_name(f"p_{target_date.strftime('%Y%m%d')}", existing_names)
                bound_lit = self.format_partition_bound_literal(nxt_date, fmt, dcol.raw_type)
                add_sql = (
                    f"ALTER TABLE {fq} ADD PARTITION {self.quote_ident(p_name)} "
                    f"VALUES LESS THAN ({bound_lit})"
                )
                live_part.partitions.append(
                    PartitionRangeItem(
                        name=p_name,
                        upper_bound_raw=bound_lit,
                        upper_bound_date=nxt_date,
                        lower_bound_date=last_upper,
                        is_maxvalue=False,
                    )
                )
                return (
                    "ADD_PARTITION",
                    [
                        DayStepAction(
                            phase="CLEANUP",
                            action_type="ADD_PARTITION",
                            sql=add_sql,
                            description=f"新增单日分区 {p_name} (< {nxt_date.isoformat()})",
                        )
                    ],
                )
            return _fallback_delete(f"不支持自动建分区的策略 {live_part.strategy}")

        # 情况 B：命中现有分区 P = live_part.partitions[found_idx]
        part = live_part.partitions[found_idx]
        low = part.lower_bound_date
        high = part.upper_bound_date

        # B1：精确单日分区 [D, D+1) -> 安全 TRUNCATE PARTITION
        if (not part.is_maxvalue) and (low == target_date) and (high == nxt_date):
            trunc_sql = f"ALTER TABLE {fq} TRUNCATE PARTITION {self.quote_ident(part.name)}{gpi_clause}"
            return (
                "TRUNCATE_PARTITION",
                [
                    DayStepAction(
                        phase="CLEANUP",
                        action_type="TRUNCATE_PARTITION",
                        sql=trunc_sql,
                        description=f"精确单日分区 {part.name} [{target_date.isoformat()}, {nxt_date.isoformat()}) 安全截断",
                    )
                ],
            )

        # B2：命中 MAXVALUE / 空洞 / 首分区 / 粗粒度月年分区 -> 决定是否 SPLIT PARTITION
        can_split = live_part.strategy == "range" and split_mode != "disabled"
        is_coarse_cal = (not part.is_maxvalue) and _is_coarse_calendar_span(low, high)
        should_split = False
        if can_split:
            if split_mode == "always_split":
                should_split = True
            elif split_mode == "maxvalue_only":
                should_split = part.is_maxvalue
            else:
                # auto_maxvalue_and_gap: 对 MAXVALUE 与空洞/首分区自动 SPLIT，对标准月/年分区保守降级 DELETE
                should_split = part.is_maxvalue or (not is_coarse_cal)

        if not should_split:
            reason = (
                "MAXVALUE 分区(已关闭 SPLIT)"
                if part.is_maxvalue
                else ("粗粒度月/年分区" if is_coarse_cal else f"跨日分区 {part.name}")
            )
            return _fallback_delete(reason)

        # 执行 SPLIT PARTITION 切出精确单日分区 [D, D+1)，再安全 TRUNCATE 该单日分区
        orig_name = part.name
        d_lit = self.format_partition_bound_literal(target_date, fmt, dcol.raw_type)
        nxt_lit = self.format_partition_bound_literal(nxt_date, fmt, dcol.raw_type)
        steps: List[DayStepAction] = []
        new_items: List[PartitionRangeItem] = []

        # 形态 1：目标日紧贴分区下界 (low == D) 且上界 > D+1 或为 MAXVALUE -> 一次 SPLIT AT (D+1)
        if low == target_date and (part.is_maxvalue or (high is not None and high > nxt_date)):
            p_day = _unique_partition_name(
                f"p_{target_date.strftime('%Y%m%d')}", existing_names, forbidden={orig_name}
            )
            split_sql = (
                f"ALTER TABLE {fq} SPLIT PARTITION {self.quote_ident(orig_name)} "
                f"AT ({nxt_lit}) INTO (PARTITION {self.quote_ident(p_day)}, PARTITION {self.quote_ident(orig_name)})"
                f"{gpi_clause}"
            )
            steps.append(
                DayStepAction(
                    phase="CLEANUP",
                    action_type="SPLIT_PARTITION",
                    sql=split_sql,
                    description=f"从分区 {orig_name} 切出单日分区 {p_day} (< {nxt_date.isoformat()})",
                )
            )
            new_items = [
                PartitionRangeItem(
                    name=p_day,
                    upper_bound_raw=nxt_lit,
                    upper_bound_date=nxt_date,
                    lower_bound_date=target_date,
                    is_maxvalue=False,
                ),
                PartitionRangeItem(
                    name=orig_name,
                    upper_bound_raw=part.upper_bound_raw,
                    upper_bound_date=high,
                    lower_bound_date=nxt_date,
                    is_maxvalue=part.is_maxvalue,
                ),
            ]
        # 形态 2：目标日紧贴分区上界 (high == D+1) 且 (low is None or low < D) -> 一次 SPLIT AT (D)
        elif (not part.is_maxvalue) and (high == nxt_date) and (low is None or low < target_date):
            desired_day = f"p_{target_date.strftime('%Y%m%d')}"
            if orig_name.lower() == desired_day.lower():
                p_day = orig_name
                p_pre = _unique_partition_name(f"p_lt_{target_date.strftime('%Y%m%d')}", existing_names, forbidden={p_day})
            else:
                p_pre = orig_name
                p_day = _unique_partition_name(desired_day, existing_names, forbidden={p_pre})
            split_sql = (
                f"ALTER TABLE {fq} SPLIT PARTITION {self.quote_ident(orig_name)} "
                f"AT ({d_lit}) INTO (PARTITION {self.quote_ident(p_pre)}, PARTITION {self.quote_ident(p_day)})"
                f"{gpi_clause}"
            )
            steps.append(
                DayStepAction(
                    phase="CLEANUP",
                    action_type="SPLIT_PARTITION",
                    sql=split_sql,
                    description=f"分裂空洞分区 {orig_name}，切出单日分区 {p_day} [{target_date.isoformat()}, {nxt_date.isoformat()})",
                )
            )
            new_items = [
                PartitionRangeItem(
                    name=p_pre,
                    upper_bound_raw=d_lit,
                    upper_bound_date=target_date,
                    lower_bound_date=low,
                    is_maxvalue=False,
                ),
                PartitionRangeItem(
                    name=p_day,
                    upper_bound_raw=nxt_lit,
                    upper_bound_date=nxt_date,
                    lower_bound_date=target_date,
                    is_maxvalue=False,
                ),
            ]
        # 形态 3：目标日位于分区内部 (low is None or low < D) 且 (MAXVALUE or high > D+1) -> 两步 SPLIT AT (D) & AT (D+1)
        else:
            p_pre = _unique_partition_name(
                f"p_lt_{target_date.strftime('%Y%m%d')}", existing_names, forbidden={orig_name}
            )
            p_day = _unique_partition_name(
                f"p_{target_date.strftime('%Y%m%d')}", existing_names, forbidden={orig_name, p_pre}
            )
            split_sql_1 = (
                f"ALTER TABLE {fq} SPLIT PARTITION {self.quote_ident(orig_name)} "
                f"AT ({d_lit}) INTO (PARTITION {self.quote_ident(p_pre)}, PARTITION {self.quote_ident(orig_name)})"
                f"{gpi_clause}"
            )
            split_sql_2 = (
                f"ALTER TABLE {fq} SPLIT PARTITION {self.quote_ident(orig_name)} "
                f"AT ({nxt_lit}) INTO (PARTITION {self.quote_ident(p_day)}, PARTITION {self.quote_ident(orig_name)})"
                f"{gpi_clause}"
            )
            steps.append(
                DayStepAction(
                    phase="CLEANUP",
                    action_type="SPLIT_PARTITION",
                    sql=split_sql_1,
                    description=f"步骤 1/2：分裂 {orig_name}，保留历史下段 {p_pre} (< {target_date.isoformat()})",
                )
            )
            steps.append(
                DayStepAction(
                    phase="CLEANUP",
                    action_type="SPLIT_PARTITION",
                    sql=split_sql_2,
                    description=f"步骤 2/2：从 {orig_name} 切出单日分区 {p_day} (< {nxt_date.isoformat()})",
                )
            )
            new_items = [
                PartitionRangeItem(
                    name=p_pre,
                    upper_bound_raw=d_lit,
                    upper_bound_date=target_date,
                    lower_bound_date=low,
                    is_maxvalue=False,
                ),
                PartitionRangeItem(
                    name=p_day,
                    upper_bound_raw=nxt_lit,
                    upper_bound_date=nxt_date,
                    lower_bound_date=target_date,
                    is_maxvalue=False,
                ),
                PartitionRangeItem(
                    name=orig_name,
                    upper_bound_raw=part.upper_bound_raw,
                    upper_bound_date=high,
                    lower_bound_date=nxt_date,
                    is_maxvalue=part.is_maxvalue,
                ),
            ]

        # 切出精确单日分区后，截断该单日分区（保留邻近所有其他日期数据毫发无损）
        steps.append(
            DayStepAction(
                phase="CLEANUP",
                action_type="TRUNCATE_PARTITION",
                sql=f"ALTER TABLE {fq} TRUNCATE PARTITION {self.quote_ident(p_day)}{gpi_clause}",
                description=f"截断已切出的单日分区 {p_day}",
            )
        )
        # 原地更新内存分区表，使连续目标日期的后续天数可直接复用新边界
        live_part.partitions[found_idx : found_idx + 1] = new_items
        tag = "SPLIT_MAXVALUE" if part.is_maxvalue else "SPLIT_GAP"
        return (tag, steps)

    def _plan_list_day_partition(
        self,
        meta: TableInspectMeta,
        live_part: PartitionInfo,
        target_date: datetime.date,
        options: Dict[str, Any],
    ) -> Tuple[str, List[DayStepAction]]:
        fq = self.format_fq_table(meta.schema_name, meta.table_name)
        assert meta.date_column is not None
        dcol = meta.date_column
        fmt = meta.detected_date_format
        allow_part = bool(options.get("allow_partition_ops", True))
        use_gpi = bool(options.get("update_global_index", True)) and live_part.has_global_index
        gpi_clause = " UPDATE GLOBAL INDEX" if use_gpi else ""

        if not allow_part or live_part.has_subpartitions or not live_part.date_col_is_partition_key:
            pred = self.format_date_predicate(dcol.name, target_date, fmt, dcol.raw_type)
            return (
                "DELETE",
                [DayStepAction(phase="CLEANUP", action_type="DELETE", sql=f"DELETE FROM {fq} WHERE {pred}", description="按日 DELETE")],
            )

        existing_names = {p.name for p in live_part.partitions}
        matched_part: Optional[PartitionRangeItem] = None
        for p in live_part.partitions:
            if p.is_default:
                continue
            for v in p.list_values:
                if try_parse_boundary_date(v) == target_date:
                    matched_part = p
                    break
            if matched_part is not None:
                break

        if matched_part is not None:
            if len(matched_part.list_values) == 1:
                return (
                    "TRUNCATE_PARTITION",
                    [
                        DayStepAction(
                            phase="CLEANUP",
                            action_type="TRUNCATE_PARTITION",
                            sql=f"ALTER TABLE {fq} TRUNCATE PARTITION {self.quote_ident(matched_part.name)}{gpi_clause}",
                            description=f"精确单值 List 分区 {matched_part.name} 安全截断",
                        )
                    ],
                )
            pred = self.format_date_predicate(dcol.name, target_date, fmt, dcol.raw_type)
            return (
                "DELETE (多值 List 分区)",
                [DayStepAction(phase="CLEANUP", action_type="DELETE", sql=f"DELETE FROM {fq} WHERE {pred}", description="多值 List 分区安全降级 DELETE")],
            )

        # 未命中现有显式 List 分区：若无 DEFAULT 分区则 ADD PARTITION，有 DEFAULT 分区则安全降级 DELETE
        if live_part.has_default_partition:
            pred = self.format_date_predicate(dcol.name, target_date, fmt, dcol.raw_type)
            return (
                "DELETE (DEFAULT List 分区)",
                [DayStepAction(phase="CLEANUP", action_type="DELETE", sql=f"DELETE FROM {fq} WHERE {pred}", description="命中 DEFAULT List 分区，安全降级 DELETE")],
            )
        p_name = _unique_partition_name(f"p_{target_date.strftime('%Y%m%d')}", existing_names)
        lit = self.format_partition_bound_literal(target_date, fmt, dcol.raw_type)
        live_part.partitions.append(PartitionRangeItem(name=p_name, upper_bound_raw=lit, list_values=[target_date.isoformat()]))
        return (
            "ADD_PARTITION",
            [
                DayStepAction(
                    phase="CLEANUP",
                    action_type="ADD_PARTITION",
                    sql=f"ALTER TABLE {fq} ADD PARTITION {self.quote_ident(p_name)} VALUES ({lit})",
                    description=f"新增 List 分区 {p_name}",
                )
            ],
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
            return f"DWS 普通表 ({meta.storage_engine} · DELETE + INSERT)"
        if not bool(options.get("allow_partition_ops", True)):
            return f"DWS {p.strategy.upper()} 分区表 (按配置使用 DELETE + INSERT)"
        if p.has_subpartitions or not p.date_col_is_partition_key:
            return f"DWS {p.strategy.upper()} 分区表 (安全降级 DELETE)"
        if p.strategy in ("hash", "value"):
            return f"DWS {p.strategy.upper()} 分区表 (安全降级 DELETE)"

        # 在克隆副本上模拟推演目标日期集合的实际操作类型
        sim = p.clone()
        tags: List[str] = []
        for d in target_dates[:31]:
            if p.strategy in ("range", "interval"):
                tag, _ = self._plan_range_day_partition(meta, sim, d, options)
            elif p.strategy == "list":
                tag, _ = self._plan_list_day_partition(meta, sim, d, options)
            else:
                tag = "DELETE"
            if tag not in tags:
                tags.append(tag)
        label = " / ".join(tags[:3]) if tags else "DELETE"
        return f"DWS {p.strategy.upper()} 分区 ({label})"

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

        if live_part_info.is_partitioned and live_part_info.strategy in ("range", "interval"):
            _, cleanup_steps = self._plan_range_day_partition(meta, live_part_info, target_date, options)
        elif live_part_info.is_partitioned and live_part_info.strategy == "list":
            _, cleanup_steps = self._plan_list_day_partition(meta, live_part_info, target_date, options)
        else:
            pred = self.format_date_predicate(dcol.name, target_date, fmt, dcol.raw_type)
            cleanup_steps = [
                DayStepAction(
                    phase="CLEANUP",
                    action_type="DELETE",
                    sql=f"DELETE FROM {fq} WHERE {pred}",
                    description=f"按日删除目标日 {target_date.isoformat()} 数据",
                )
            ]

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
    # 集群会话监听与跨 CN 查杀 (rdam.kill_lock 系统化升级)
    # ------------------------------------------------------------------

    @staticmethod
    def _is_truthy_db_bool(val: Any) -> bool:
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return int(val) != 0
        s = str(val or "").strip().lower()
        return s in ("t", "true", "1", "yes", "y")

    @staticmethod
    def _classify_kill_error(err_text: str) -> str:
        low = str(err_text or "").lower()
        if any(
            k in low
            for k in (
                "permission",
                "superuser",
                "must be a member",
                "must be member",
                "privilege",
                "not allowed",
                "access denied",
                "权限",
            )
        ):
            return "permission_denied"
        return "error"

    def build_terminate_sql(self, pid: int, *, mode: str = "terminate", coorname: str = "") -> str:
        """构造华为 DWS 跨 CN 查杀 SQL（严格复用验证通过的 $$...$$ 定界语法）."""
        safe_pid = validate_pid(pid)
        fn = "pg_cancel_backend" if str(mode or "terminate").strip().lower() == "cancel" else "pg_terminate_backend"
        clean_cn = str(coorname or "").strip()
        if clean_cn:
            safe_cn = validate_node_name(clean_cn)
            return f"EXECUTE DIRECT ON ({safe_cn}) $$SELECT {fn}({safe_pid})$$"
        return f"SELECT {fn}({safe_pid})"

    def terminate_session(
        self,
        session: ManagedDbSession,
        session_id: str,
        *,
        mode: str = "terminate",
        coorname: str = "",
    ) -> Dict[str, Any]:
        """对指定 CN 与 PID 下发 pg_terminate_backend / pg_cancel_backend 并核验布尔返回值."""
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
        """探测 DWS 全集群会话 (pgxc_stat_activity) 并融合真实表锁视图 (pgxc_locks / pg_locks)."""
        _ = filters
        # 1. 识别当前连接自身 (pid, cn, db)
        self_row = session.probe_one("SELECT pg_backend_pid(), pgxc_node_str(), current_database()")
        if not self_row:
            self_row = session.probe_one("SELECT pg_backend_pid(), '', current_database()")
        self_pid = int(self_row[0]) if (self_row and self_row[0] is not None) else -1
        self_cn = str(self_row[1] or "").strip() if (self_row and len(self_row) > 1) else ""
        self_db = str(self_row[2] or "").strip() if (self_row and len(self_row) > 2) else ""

        # 2. 探测集群会话视图（优先 pgxc_stat_activity，兼容无 waiting 列及单机 pg_stat_activity 降级）
        rows = session.probe_all(
            """
            SELECT
                COALESCE(coorname, '') AS coorname,
                pid,
                COALESCE(datname, '') AS datname,
                COALESCE(usename, '') AS usename,
                COALESCE(application_name, '') AS application_name,
                COALESCE(client_addr::text, 'local') AS client_ip,
                COALESCE(state, '') AS state,
                COALESCE(waiting, false) AS waiting,
                COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - query_start))::integer, 0) AS query_sec,
                COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - xact_start))::integer, 0) AS xact_sec,
                COALESCE(query, '') AS query
            FROM pgxc_stat_activity
            WHERE coorname IS NOT NULL
            """
        )
        if rows is None:
            rows = session.probe_all(
                """
                SELECT
                    COALESCE(coorname, '') AS coorname,
                    pid,
                    COALESCE(datname, '') AS datname,
                    COALESCE(usename, '') AS usename,
                    COALESCE(application_name, '') AS application_name,
                    COALESCE(client_addr::text, 'local') AS client_ip,
                    COALESCE(state, '') AS state,
                    false AS waiting,
                    COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - query_start))::integer, 0) AS query_sec,
                    COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - xact_start))::integer, 0) AS xact_sec,
                    COALESCE(query, '') AS query
                FROM pgxc_stat_activity
                WHERE coorname IS NOT NULL
                """
            )
        if rows is None:
            rows = session.probe_all(
                """
                SELECT
                    '' AS coorname,
                    pid,
                    COALESCE(datname, '') AS datname,
                    COALESCE(usename, '') AS usename,
                    COALESCE(application_name, '') AS application_name,
                    COALESCE(client_addr::text, 'local') AS client_ip,
                    COALESCE(state, '') AS state,
                    false AS waiting,
                    COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - query_start))::integer, 0) AS query_sec,
                    COALESCE(EXTRACT(EPOCH FROM (clock_timestamp() - xact_start))::integer, 0) AS xact_sec,
                    COALESCE(query, '') AS query
                FROM pg_stat_activity
                """
            )
        if rows is None:
            raise RuntimeError("无法查询 pgxc_stat_activity / pg_stat_activity，请确认当前账号具备会话监控权限")

        # 3. 事务安全探测真实表锁（优先 pgxc_locks，无视图/权限则降级本地 pg_locks）
        lock_source = "none"
        locks_by_key: Dict[Tuple[str, int], List[Dict[str, Any]]] = {}
        locks_by_pid: Dict[int, List[Dict[str, Any]]] = {}

        lock_rows = session.probe_all(
            """
            SELECT COALESCE(l.node_name, ''), l.pid, n.nspname, c.relname, l.mode, l.granted
            FROM pgxc_locks l
            JOIN pg_class c ON l.relation = c.oid
            JOIN pg_namespace n ON c.relnamespace = n.oid
            WHERE l.relation IS NOT NULL
            """
        )
        if lock_rows is not None:
            lock_source = "pgxc_locks"
        else:
            lock_rows = session.probe_all(
                """
                SELECT '', l.pid, n.nspname, c.relname, l.mode, l.granted
                FROM pg_locks l
                JOIN pg_class c ON l.relation = c.oid
                JOIN pg_namespace n ON c.relnamespace = n.oid
                WHERE l.relation IS NOT NULL
                """
            )
            if lock_rows is not None:
                lock_source = "pg_locks"

        for lr in lock_rows or ():
            if len(lr) < 6 or lr[1] is None:
                continue
            l_node = str(lr[0] or "").strip() or self_cn
            try:
                l_pid = int(lr[1])
            except Exception:
                continue
            l_sch = str(lr[2] or "").strip()
            l_tbl = str(lr[3] or "").strip()
            l_mode = str(lr[4] or "").strip()
            l_granted = self._is_truthy_db_bool(lr[5])
            entry = {
                "schema_name": l_sch,
                "table_name": l_tbl,
                "fq_name": f"{l_sch}.{l_tbl}" if l_sch else l_tbl,
                "mode": l_mode,
                "granted": l_granted,
            }
            if l_node:
                locks_by_key.setdefault((l_node, l_pid), []).append(entry)
            locks_by_pid.setdefault(l_pid, []).append(entry)

        out: List[Dict[str, Any]] = []
        for r in rows:
            if len(r) < 11 or r[1] is None:
                continue
            cn = str(r[0] or "").strip()
            try:
                pid = int(r[1])
            except Exception:
                continue
            datname = str(r[2] or "").strip()
            usename = str(r[3] or "").strip()
            app_name = str(r[4] or "").strip()
            client_ip = str(r[5] or "local").strip() or "local"
            state = str(r[6] or "").strip()
            waiting = self._is_truthy_db_bool(r[7])
            query_sec = max(0, int(r[8] or 0))
            xact_sec = max(0, int(r[9] or 0))
            query = str(r[10] or "")

            sess_locks = locks_by_key.get((cn, pid)) if cn else None
            if sess_locks is None and (not cn or cn == self_cn):
                sess_locks = locks_by_pid.get(pid, [])
            sess_locks = sess_locks or []

            is_self = pid == self_pid and (not self_cn or not cn or cn == self_cn)
            is_same_db = (not self_db) or (not datname) or (datname.lower() == self_db.lower())

            out.append(
                {
                    "session_key": f"{cn}:{pid}" if cn else f"local:{pid}",
                    "coorname": cn,
                    "pid": pid,
                    "datname": datname,
                    "usename": usename,
                    "application_name": app_name,
                    "client_ip": client_ip,
                    "state": state,
                    "waiting": waiting,
                    "query_sec": query_sec,
                    "xact_sec": xact_sec,
                    "duration_sec": max(query_sec, xact_sec if "transaction" in state.lower() else query_sec),
                    "query": query,
                    "short_query": make_short_query(query, 80),
                    "locks": sess_locks,
                    "blocking_pids": [],
                    "is_self": is_self,
                    "is_same_db": is_same_db,
                    "is_meta_query": is_meta_monitor_query(query),
                    "lock_source": lock_source,
                }
            )
        return out

    # ------------------------------------------------------------------
    # 华为 DWS DDL 结构化提取、目标探查、安全备份与数据回插
    # ------------------------------------------------------------------

    def _pg_helper(self) -> PostgresDialectAdapter:
        helper = PostgresDialectAdapter(db_type="POSTGRESQL", default_schema=self.default_schema)
        helper.server_version = self.server_version
        return helper

    def probe_ddl_env(self, session: ManagedDbSession) -> Dict[str, Any]:
        env = self._pg_helper().probe_ddl_env(session)
        env["is_dws"] = True
        env["env_name"] = "华为 DWS (分布式)"
        return env

    def extract_table_ddl(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
        *,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        eff_env = env or self.probe_ddl_env(session)
        if not eff_env.get("has_tabledef_func"):
            return self._pg_helper().extract_table_ddl(session, schema_name, table_name, env=eff_env)

        rel_row = session.query_one(
            """
            SELECT c.oid, n.nspname::text, c.relname::text, c.relkind::text, c.reloptions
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
        relopts = parse_pg_array_text(rel_row[4])

        if relkind in ("v", "m"):
            raise ValueError(f"对象 [{act_schema}.{act_table}] 为视图而非物理表，无法提取建表 DDL")

        ddl_raw = session.query_scalar("SELECT pg_get_tabledef(%s)", (table_oid,), default="")
        if not str(ddl_raw or "").strip():
            return self._pg_helper().extract_table_ddl(session, act_schema, act_table, env=eff_env)

        ddl_text = str(ddl_raw)
        ddl_text = re.sub(r'\s+TO\s+GROUP\s+("[^"]+"|[a-zA-Z0-9_\'\.]+)', "", ddl_text, flags=re.IGNORECASE)
        ddl_text = re.sub(r"\s+TO\s+NODE\s*\([^\)]+\)", "", ddl_text, flags=re.IGNORECASE)
        ddl_text = re.sub(
            r'\s+USING\s+INDEX\s+TABLESPACE\s+("[^"]+"|[a-zA-Z0-9_\'\.]+)',
            "",
            ddl_text,
            flags=re.IGNORECASE,
        )
        ddl_text = re.sub(r'\s+TABLESPACE\s+("[^"]+"|[a-zA-Z0-9_\'\.]+)', "", ddl_text, flags=re.IGNORECASE)

        col_rows = (
            session.probe_all(
                """
                SELECT a.attname::text
                FROM pg_catalog.pg_attribute a
                WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
                ORDER BY a.attnum
                """,
                (table_oid,),
            )
            or []
        )
        col_names = [str(r[0]) for r in col_rows]

        meta_row = session.probe_one(
            """
            SELECT
                COALESCE(MAX(CASE upper(COALESCE(xc.pclocatortype, ''))
                    WHEN 'H' THEN 'HASH'
                    WHEN 'R' THEN 'REPLICATION'
                    WHEN 'N' THEN 'ROUNDROBIN'
                    ELSE 'NONE'
                END), 'NONE'),
                COALESCE(MAX(CASE lower(COALESCE(c.parttype, 'n'))
                    WHEN 'p' THEN '分区表'
                    ELSE '普通表'
                END), '普通表')
            FROM pg_catalog.pg_class c
            LEFT JOIN pg_catalog.pgxc_class xc ON xc.pcrelid = c.oid
            WHERE c.oid = %s
            """,
            (table_oid,),
        )
        dist_type = str(meta_row[0]) if meta_row and meta_row[0] else "NONE"
        part_type = str(meta_row[1]) if meta_row and meta_row[1] else "普通表"
        storage_type = (
            "列存(COLUMN)"
            if any("orientation=column" in opt.lower() for opt in relopts)
            else "行存(ROW)"
        )
        has_fk = bool(re.search(r"\bFOREIGN\s+KEY\b", ddl_text, re.IGNORECASE))
        return {
            "schema_name": act_schema,
            "table_name": act_table,
            "col_count": len(col_names),
            "storage_type": storage_type,
            "dist_type": dist_type,
            "part_type": part_type,
            "ddl_content": ddl_text.strip() + "\n",
            "export_time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "is_partitioned": part_type == "分区表",
            "has_fk": has_fk,
            "index_count": len(re.findall(r"\bCREATE\s+(?:UNIQUE\s+)?INDEX\b", ddl_text, re.IGNORECASE)),
            "comment_count": len(re.findall(r"\bCOMMENT\s+ON\b", ddl_text, re.IGNORECASE)),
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
        return self._pg_helper().inspect_target_table_for_sync(session, schema_name, table_name, env=env)

    def apply_lock_timeout(self, session: ManagedDbSession, seconds: int = 5) -> str:
        return self._pg_helper().apply_lock_timeout(session, seconds=seconds)

    def ensure_schema_exists(self, session: ManagedDbSession, schema_name: str) -> Tuple[str, Optional[str]]:
        return self._pg_helper().ensure_schema_exists(session, schema_name)

    def backup_existing_table(
        self,
        session: ManagedDbSession,
        target_info: Dict[str, Any],
        bak_suffix: str,
        *,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        return self._pg_helper().backup_existing_table(session, target_info, bak_suffix, env=env)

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
        return self._pg_helper().restore_data_from_backup(
            session, new_schema, new_table, bak_schema, bak_table, env=env
        )

    def list_backup_tables(
        self,
        session: ManagedDbSession,
        *,
        schema_filter: str = "",
        env: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        return self._pg_helper().list_backup_tables(session, schema_filter=schema_filter, env=env)

    def drop_backup_table(
        self,
        session: ManagedDbSession,
        schema_name: str,
        table_name: str,
        *,
        cascade: bool = False,
        env: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        return self._pg_helper().drop_backup_table(
            session, schema_name, table_name, cascade=cascade, env=env
        )
