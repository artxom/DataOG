"""星环 Inceptor / ArgoDB 方言适配器 (dialects/inceptor.py).

全面覆盖：
- ORC ACID 事务表（非分区、单键 Hive 分区、多键 Hive 分区、Range 分区）；
- ArgoDB / Holodesk 表（原生 CRUD、单值分区、Range 分区、多键分区）；
- 非 ACID 普通 Hive/Inceptor 表（单键/多键分区走 INSERT OVERWRITE 或 DROP+动态分区 INSERT；非分区非 ACID 预检精准阻断）；
- 兼容 JDBC `rowcount == -1`，配合执行后计数核验确保审计行数真实可靠。
"""

from __future__ import annotations

import datetime
import re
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
    is_string_column_type,
    pattern_matches,
    try_parse_boundary_date,
)

_RANGE_PART_DEF_RE = re.compile(
    r"PARTITION\s+`?([a-zA-Z0-9_]+)`?\s+VALUES\s+LESS\s+THAN\s*\(([^)]+)\)",
    re.IGNORECASE,
)


def parse_describe_formatted_rows(rows: Sequence[Tuple[Any, ...]]) -> Dict[str, Any]:
    """解析 Inceptor / Hive / ArgoDB `DESCRIBE FORMATTED` 输出结构（兼容多版本 TDH 缩进与列布局）."""
    regular_cols: List[ColumnMeta] = []
    hive_part_cols: List[ColumnMeta] = []
    range_part_cols: List[str] = []
    range_part_col_metas: List[ColumnMeta] = []
    table_type = "MANAGED_TABLE"
    table_params: Dict[str, str] = {}
    storage_info: Dict[str, str] = {}

    section = "columns"
    ordinal = 0
    for row in rows:
        c0 = str(row[0] if len(row) > 0 and row[0] is not None else "").strip()
        c1 = str(row[1] if len(row) > 1 and row[1] is not None else "").strip()
        c2 = str(row[2] if len(row) > 2 and row[2] is not None else "").strip()
        low0 = c0.lower()

        if low0.startswith("# col_name"):
            continue
        if low0.startswith("# partition information"):
            section = "hive_part"
            continue
        if low0.startswith("# range partition"):
            section = "range_part"
            continue
        if low0.startswith("# detailed table information"):
            section = "detailed"
            continue
        if low0.startswith("# storage information") or low0.startswith("# storage desc"):
            section = "storage"
            continue
        if low0.startswith("# "):
            section = "other"
            continue
        if not c0 and not c1:
            continue

        if section == "columns":
            if c0 and c1 and not c0.startswith("#"):
                ordinal += 1
                regular_cols.append(ColumnMeta(name=c0, raw_type=c1, ordinal=ordinal))
        elif section == "hive_part":
            if c0 and c1 and not c0.startswith("#"):
                ordinal += 1
                hive_part_cols.append(ColumnMeta(name=c0, raw_type=c1, ordinal=ordinal, is_partition_key=True))
        elif section == "range_part":
            if c0 and not c0.startswith("#"):
                range_part_cols.append(c0)
                if c1:
                    ordinal += 1
                    range_part_col_metas.append(
                        ColumnMeta(name=c0, raw_type=c1, ordinal=ordinal, is_partition_key=True)
                    )
        elif section == "detailed":
            k = c0.rstrip(":").strip().lower()
            if k == "table type":
                table_type = c1.upper() or table_type
            elif k == "table parameters":
                if c1:
                    table_params[c1.strip().lower()] = c2.strip()
            elif not c0 and c1:
                table_params[c1.strip().lower()] = c2.strip()
            elif c0 and not c0.endswith(":") and c1:
                # 兼容某些 JDBC 驱动剥离空首列后变为 (param_key, param_val) 的行布局
                table_params[k] = c1.strip()
        elif section == "storage":
            k = c0.rstrip(":").strip().lower()
            if k in ("storage desc params", "storage parameters"):
                if c1:
                    storage_info[c1.strip().lower()] = c2.strip()
            elif k:
                storage_info[k] = c1.strip()
            elif c1:
                storage_info[c1.strip().lower()] = c2.strip()

    return {
        "regular_cols": regular_cols,
        "hive_part_cols": hive_part_cols,
        "range_part_cols": range_part_cols,
        "range_part_col_metas": range_part_col_metas,
        "table_type": table_type,
        "table_params": table_params,
        "storage_info": storage_info,
    }


def parse_inceptor_create_table_range_partitions(ddl_text: str) -> Tuple[List[str], List[PartitionRangeItem]]:
    """从 `SHOW CREATE TABLE` 文本中解析 Range 分区键与各分区上界."""
    keys: List[str] = []
    m_key = re.search(r"PARTITIONED\s+BY\s+RANGE\s*\(([^)]+)\)", ddl_text, re.IGNORECASE)
    if m_key:
        for raw_k in m_key.group(1).split(","):
            tok = raw_k.strip().split()[0].strip("`\" ")
            if tok:
                keys.append(tok)

    items: List[PartitionRangeItem] = []
    for m in _RANGE_PART_DEF_RE.finditer(ddl_text):
        pname = m.group(1).strip()
        braw = m.group(2).strip()
        is_max = braw.upper() == "MAXVALUE"
        bdate = None if is_max else try_parse_boundary_date(braw)
        items.append(
            PartitionRangeItem(
                name=pname,
                upper_bound_raw=braw,
                upper_bound_date=bdate,
                is_maxvalue=is_max,
            )
        )
    if items:
        items.sort(key=lambda x: (1 if x.is_maxvalue else 0, x.upper_bound_date or datetime.date.max, x.name))
        prev_u: Optional[datetime.date] = None
        for it in items:
            it.lower_bound_date = prev_u
            if not it.is_maxvalue and it.upper_bound_date is not None:
                prev_u = it.upper_bound_date
    return keys, items


class InceptorDialectAdapter(DialectAdapter):
    """星环 Inceptor / ArgoDB (ORC ACID & Holodesk) 方言适配器."""

    @property
    def capabilities(self) -> DialectCapabilities:
        is_argo = self.db_type == "ARGODB"
        return DialectCapabilities(
            dialect_id="ARGODB" if is_argo else "INCEPTOR",
            display_name="星环 ArgoDB (Holodesk)" if is_argo else "星环 Inceptor (ORC ACID / ArgoDB)",
            identifier_quote="`",
            supports_transactional_ddl=False,
            supports_dml_rollback=False,
            supports_savepoint=False,
            supports_split_partition=False,
            supports_insert_overwrite=True,
            supports_acid_delete=True,
            rowcount_reliable=False,
            default_commit_mode="per_day",
            supports_session_kill=False,
            supports_ddl_extract=True,
            supports_physical_tuning=True,
            notes="全面支持 ORC ACID 事务表、ArgoDB Holodesk CRUD 表与单/多键 Hive 及 Range 分区，自动按天落账并核验写入行数",
        )

    def probe_runtime_mode(self, session: ManagedDbSession) -> Dict[str, str]:
        self.sql_compatibility = "ARGODB" if self.db_type == "ARGODB" else "INCEPTOR"
        ver = session.probe_scalar("SELECT version()", default="")
        if ver:
            self.server_version = str(ver).strip()
        return {"sql_compatibility": self.sql_compatibility, "server_version": self.server_version}

    def get_current_schema(self, session: ManagedDbSession) -> str:
        cur = session.probe_scalar("SELECT current_database()", default="")
        if cur:
            return str(cur).strip()
        return self.default_schema or "default"

    def format_string_timestamp_select_expr(self, qcol: str, target_date: datetime.date) -> str:
        return f"CONCAT('{target_date.strftime('%Y-%m-%d')}', SUBSTR({qcol}, 11))"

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
            return f"CAST('{d.strftime('%Y-%m-%d')} 00:00:00' AS TIMESTAMP)"
        if is_string_column_type(col_raw_type):
            return f"'{d.strftime('%Y-%m-%d')}'"
        return f"CAST('{d.strftime('%Y-%m-%d')}' AS DATE)"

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
            return f"'{d.strftime('%Y-%m-%d')} 00:00:00'"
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
            delta_sec = delta_days * 86400
            sign = "+" if delta_sec > 0 else "-"
            return f"CAST(FROM_UNIXTIME(UNIX_TIMESTAMP({qcol}) {sign} {abs(delta_sec)}) AS TIMESTAMP)"
        return self.format_date_literal(target_date, fmt, col_raw_type)

    def resolve_tables(
        self,
        session: ManagedDbSession,
        *,
        selected_tables: Sequence[str],
        table_patterns: str,
        escape_underscore: bool = True,
    ) -> List[Tuple[str, str]]:
        cur_db = self.get_current_schema(session)
        rules: List[Tuple[str, str, bool]] = []
        for fq in selected_tables or ():
            s, t, _ = compile_table_rule(fq, default_schema=cur_db, escape_underscore=True)
            if t:
                rules.append((s or cur_db, t, False))
        for raw_line in re.split(r"[,，;\n]+", str(table_patterns or "")):
            tok = raw_line.strip()
            if not tok:
                continue
            s, t, is_wild = compile_table_rule(tok, default_schema=cur_db, escape_underscore=escape_underscore)
            if t:
                rules.append((s or cur_db, t, is_wild))

        if not rules:
            return []

        # 确定需要扫描的数据库清单（无库名通配符时仅扫描规则指明的库，避免全集群 SHOW TABLES 慢）
        need_all_dbs = any(("%" in sp or "*" in sp or (not escape_underscore and "_" in sp)) for sp, _, _ in rules)
        if need_all_dbs:
            try:
                all_dbs = [str(r[0]).strip() for r in session.query_all("SHOW DATABASES") if r and r[0]]
            except Exception:
                all_dbs = [cur_db]
            target_dbs = [
                db
                for db in all_dbs
                if db.lower() not in SYSTEM_SCHEMAS
                and any(
                    pattern_matches(db, sp, escape_underscore=(True if not iw else escape_underscore))
                    for sp, _, iw in rules
                )
            ]
        else:
            target_dbs = sorted({sp for sp, _, _ in rules if sp and sp.lower() not in SYSTEM_SCHEMAS})

        matched: List[Tuple[str, str]] = []
        seen: set[Tuple[str, str]] = set()
        for db in target_dbs:
            try:
                trows = session.query_all(f"SHOW TABLES IN {self.quote_ident(db)}")
            except Exception:
                continue
            for tr in trows:
                if not tr:
                    continue
                # Inceptor 某些版本返回 (tab_name,) 或 (database, tableName, isTemporary)
                tname = str(tr[1] if len(tr) >= 2 and str(tr[0]).lower() == db.lower() else tr[0]).strip()
                if not tname:
                    continue
                for sp, tp, is_wild in rules:
                    eff_esc = True if not is_wild else escape_underscore
                    if pattern_matches(db, sp, escape_underscore=eff_esc) and pattern_matches(
                        tname, tp, escape_underscore=eff_esc
                    ):
                        key = (db, tname)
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
        meta = TableInspectMeta(
            schema_name=schema_name,
            table_name=table_name,
            sql_compatibility=self.sql_compatibility or ("ARGODB" if self.db_type == "ARGODB" else "INCEPTOR"),
        )
        fq = self.format_fq_table(schema_name, table_name)
        try:
            desc_rows = session.query_all(f"DESCRIBE FORMATTED {fq}")
        except Exception as exc:
            meta.blockers.append(f"无法探测表结构 (DESCRIBE FORMATTED 失败): {exc}")
            return meta

        parsed = parse_describe_formatted_rows(desc_rows)
        table_type = parsed["table_type"]
        params = parsed["table_params"]
        sinfo = parsed["storage_info"]

        if "VIEW" in table_type:
            meta.object_type = "VIEW"
            meta.blockers.append("目标对象为虚拟视图 (VIRTUAL_VIEW)，无法执行写入复制")
            return meta
        if "EXTERNAL" in table_type:
            meta.object_type = "EXTERNAL_TABLE"
            meta.warnings.append("目标表为外部表 (EXTERNAL_TABLE)，请确认存储目录写权限与下游共享影响")

        # 识别存储引擎：ArgoDB Holodesk / ORC ACID / 普通非 ACID Hive
        joined_storage = " ".join(
            [
                str(params.get("storage_handler") or ""),
                str(sinfo.get("storage handler") or ""),
                str(sinfo.get("storage_handler") or ""),
                str(sinfo.get("inputformat") or ""),
                str(sinfo.get("outputformat") or ""),
                str(sinfo.get("serde library") or ""),
            ]
        ).lower()
        is_holodesk = any(k in joined_storage for k in ("holodesk", "argodb", "inceptor.crud"))
        is_orc_acid = str(params.get("transactional") or "").strip().lower() == "true"

        if is_holodesk:
            meta.storage_engine = "HOLODESK"
            meta.is_transactional = True
        elif is_orc_acid:
            meta.storage_engine = "ORC_ACID"
            meta.is_transactional = True
        elif self.db_type == "ARGODB" and "textinputformat" not in joined_storage and "parquet" not in joined_storage:
            meta.storage_engine = "HOLODESK"
            meta.is_transactional = True
        else:
            meta.storage_engine = "HIVE_NON_ACID"
            meta.is_transactional = False

        # 合并普通列、Hive 分区列与可能仅出现在 # Range Partition Information 中的列
        regular_cols: List[ColumnMeta] = parsed["regular_cols"]
        hive_part_cols: List[ColumnMeta] = parsed["hive_part_cols"]
        range_part_col_metas: List[ColumnMeta] = parsed.get("range_part_col_metas") or []
        all_cols: List[ColumnMeta] = list(regular_cols) + list(hive_part_cols)
        known_names_low = {c.name.lower() for c in all_cols}
        for rc in range_part_col_metas:
            if rc.name.lower() not in known_names_low:
                all_cols.append(rc)
                known_names_low.add(rc.name.lower())

        meta.columns = all_cols
        meta.extra["regular_columns"] = [c.name for c in regular_cols]
        meta.extra["hive_part_columns"] = [c.name for c in hive_part_cols]

        target_col_low = str(date_column or "").strip().lower()
        for cm in all_cols:
            if cm.name.lower() == target_col_low:
                meta.date_column = cm
                break
        if meta.date_column is None:
            meta.blockers.append(f"缺失日期字段 [{date_column}]")
            return meta

        # 始终轻探 SHOW CREATE TABLE（用于兜底识别 STORED AS HOLODESK / transactional=true 与 PARTITIONED BY RANGE，
        # 避免不同 TDH 版本 DESCRIBE FORMATTED 将 Range 分区列放在 # Partition Information 下导致误判）
        ddl_rows = session.probe_all(f"SHOW CREATE TABLE {fq}") or []
        ddl_text = "\n".join(str(r[0]) for r in ddl_rows if r and r[0])

        if ddl_text:
            low_ddl = ddl_text.lower()
            if "stored as holodesk" in low_ddl:
                meta.storage_engine = "HOLODESK"
                meta.is_transactional = True
            elif (
                '"transactional"="true"' in low_ddl
                or "'transactional'='true'" in low_ddl
                or '"transactional" = "true"' in low_ddl
                or "'transactional' = 'true'" in low_ddl
            ):
                if meta.storage_engine != "HOLODESK":
                    meta.storage_engine = "ORC_ACID"
                meta.is_transactional = True

        # 探测分区形态：优先识别 PARTITIONED BY RANGE，其次为 Hive 单键/多键分区
        pinfo = PartitionInfo()
        is_range_ddl = bool(ddl_text and re.search(r"PARTITIONED\s+BY\s+RANGE", ddl_text, re.IGNORECASE))
        if is_range_ddl:
            rkeys, ritems = parse_inceptor_create_table_range_partitions(ddl_text)
            if not rkeys and parsed["range_part_cols"]:
                rkeys = list(parsed["range_part_cols"])
            elif not rkeys and hive_part_cols:
                rkeys = [c.name for c in hive_part_cols]
            pinfo.is_partitioned = True
            pinfo.strategy = "range"
            pinfo.partition_keys = rkeys
            pinfo.date_col_is_partition_key = len(rkeys) == 1 and rkeys[0].lower() == target_col_low
            pinfo.has_maxvalue_partition = any(it.is_maxvalue for it in ritems)
            pinfo.partitions = ritems
            for cm in meta.columns:
                if cm.name.lower() in {k.lower() for k in rkeys}:
                    cm.is_partition_key = True
            # 若 TDH 将 Range 键归入 hive_part_cols，清空 hive_part_columns 避免误按 Hive 动态分区语法拼接
            meta.extra["hive_part_columns"] = []
        elif hive_part_cols:
            pinfo.is_partitioned = True
            pinfo.partition_keys = [c.name for c in hive_part_cols]
            pinfo.strategy = "hive_single" if len(hive_part_cols) == 1 else "hive_multi"
            pinfo.date_col_is_partition_key = any(c.name.lower() == target_col_low for c in hive_part_cols)
            meta.extra["date_col_is_first_part_key"] = hive_part_cols[0].name.lower() == target_col_low
        elif parsed["range_part_cols"]:
            pinfo.is_partitioned = True
            pinfo.strategy = "range"
            pinfo.partition_keys = list(parsed["range_part_cols"])
            pinfo.date_col_is_partition_key = (
                len(pinfo.partition_keys) == 1 and pinfo.partition_keys[0].lower() == target_col_low
            )

        meta.partition_info = pinfo

        # 探测日期格式
        override = str((options or {}).get("date_format_override") or "auto")
        fmt, src_desc, has_time = self.probe_date_format(
            session, schema_name, table_name, meta.date_column, source_date, override=override
        )
        meta.detected_date_format = fmt
        meta.format_detection_source = src_desc
        meta.has_non_midnight_time = has_time

        # 非 ACID 可写性检查（提前阻断无法安全清理目标日的非 ACID 非分区/非日期分区表）
        if not meta.is_transactional:
            if not pinfo.is_partitioned or not pinfo.date_col_is_partition_key:
                meta.blockers.append(
                    "非 ACID 普通 Inceptor 表且未按日期列分区，不支持 DELETE，无法安全清理目标日数据；建议转换为 ORC ACID / ArgoDB Holodesk 表或按日期列分区"
                )
            elif pinfo.strategy == "range" and not pinfo.partitions:
                meta.blockers.append(
                    "非 ACID Range 分区表未能解析到精确单日分区边界，无法安全执行截断或 DELETE"
                )
        else:
            if meta.storage_engine == "ORC_ACID":
                meta.warnings.append("ORC ACID 事务表：支持 ACID DELETE/INSERT 与分区覆写（注意集群需启用事务模式）")
            elif meta.storage_engine == "HOLODESK":
                meta.warnings.append("ArgoDB Holodesk 表：原生支持 CRUD DELETE/INSERT 与多形态分区")

        if pinfo.is_partitioned and pinfo.strategy == "hive_multi" and pinfo.date_col_is_partition_key:
            meta.warnings.append(
                f"多键分区表 ({','.join(pinfo.partition_keys)})：执行时将自动启用动态分区 (hive.exec.dynamic.partition.mode=nonstrict)"
            )

        return meta

    def _build_session_prep_steps(self, options: Dict[str, Any], *, need_dynamic_partition: bool = False) -> List[DayStepAction]:
        steps: List[DayStepAction] = []
        txn_type = str((options or {}).get("inceptor_txn_type") or "").strip()
        if txn_type and re.match(r"^[a-zA-Z0-9_.-]+$", txn_type):
            steps.append(
                DayStepAction(
                    phase="PREPARE",
                    action_type="SET_SESSION",
                    sql=f"SET transaction.type={txn_type}",
                    description=f"设置 Inceptor 事务模式 transaction.type={txn_type}",
                )
            )
        if need_dynamic_partition:
            steps.append(
                DayStepAction(
                    phase="PREPARE",
                    action_type="SET_SESSION",
                    sql="SET hive.exec.dynamic.partition=true",
                    description="启用 Hive/Inceptor 动态分区写入",
                )
            )
            steps.append(
                DayStepAction(
                    phase="PREPARE",
                    action_type="SET_SESSION",
                    sql="SET hive.exec.dynamic.partition.mode=nonstrict",
                    description="启用非严格动态分区模式",
                )
            )
        return steps

    def _plan_range_cleanup(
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

        allow_part = bool(options.get("allow_partition_ops", True))
        if not allow_part or not live_part.date_col_is_partition_key or any(
            (not p.is_maxvalue and p.upper_bound_date is None) for p in live_part.partitions
        ):
            return (
                "DELETE",
                [DayStepAction(phase="CLEANUP", action_type="DELETE", sql=del_sql, description="按日 DELETE")],
            )

        nxt = target_date + datetime.timedelta(days=1)
        found: Optional[PartitionRangeItem] = None
        for p in live_part.partitions:
            if p.is_maxvalue or (p.upper_bound_date is not None and target_date < p.upper_bound_date):
                found = p
                break

        if found is None:
            last_u = live_part.partitions[-1].upper_bound_date if live_part.partitions else None
            existing_low = {p.name.lower() for p in live_part.partitions}
            base_name = f"p_{target_date.strftime('%Y%m%d')}"
            p_name = base_name
            if p_name.lower() in existing_low:
                for idx in range(1, 1000):
                    cand = f"{base_name}_{idx}"
                    if cand.lower() not in existing_low:
                        p_name = cand
                        break
            bound_lit = self.format_partition_bound_literal(nxt, fmt, dcol.raw_type)
            live_part.partitions.append(
                PartitionRangeItem(
                    name=p_name,
                    upper_bound_raw=bound_lit,
                    lower_bound_date=last_u,
                    upper_bound_date=nxt,
                )
            )
            return (
                "ADD_PARTITION",
                [
                    DayStepAction(
                        phase="CLEANUP",
                        action_type="ADD_PARTITION",
                        sql=f"ALTER TABLE {fq} ADD PARTITION {self.quote_ident(p_name)} VALUES LESS THAN ({bound_lit})",
                        description=f"新增 Range 分区 {p_name}",
                    )
                ],
            )

        if (not found.is_maxvalue) and found.lower_bound_date == target_date and found.upper_bound_date == nxt:
            # 外部表 (EXTERNAL_TABLE) 在 Inceptor 中禁止 TRUNCATE
            if meta.object_type == "EXTERNAL_TABLE":
                if meta.is_transactional:
                    return (
                        "DELETE (外部表安全降级)",
                        [DayStepAction(phase="CLEANUP", action_type="DELETE", sql=del_sql, description="外部表不支持 TRUNCATE，安全降级 ACID DELETE")],
                    )
                raise RuntimeError(f"非 ACID 外部 Range 分区表 [{fq}] 不支持 TRUNCATE 也不支持 DELETE，已阻断")

            # 使用 Inceptor/ArgoDB 原生 TRUNCATE TABLE ... PARTITION 语法，并在事务表上挂接 ACID DELETE 兜底
            return (
                "TRUNCATE_PARTITION",
                [
                    DayStepAction(
                        phase="CLEANUP",
                        action_type="TRUNCATE_PARTITION",
                        sql=f"TRUNCATE TABLE {fq} PARTITION ({self.quote_ident(found.name)})",
                        description=f"精确单日 Range 分区 {found.name} 安全截断（若版本语法差异自动降级 ACID DELETE）",
                        use_savepoint=False,
                        fallback_sql=del_sql if meta.is_transactional else "",
                        fallback_action_type="DELETE" if meta.is_transactional else "",
                    )
                ],
            )

        if meta.is_transactional:
            return (
                "DELETE (粗粒度/MAXVALUE Range 分区)",
                [DayStepAction(phase="CLEANUP", action_type="DELETE", sql=del_sql, description="粗粒度或 MAXVALUE Range 分区安全降级 ACID DELETE")],
            )
        raise RuntimeError(f"非 ACID Range 分区表命中非单日分区 [{found.name}]，拒绝执行以避免误清空多日数据")

    def describe_table_strategy(
        self,
        meta: TableInspectMeta,
        target_dates: Sequence[datetime.date],
        options: Dict[str, Any],
    ) -> str:
        if meta.blockers:
            return "阻断（无法执行）"
        p = meta.partition_info
        eng = "ArgoDB Holodesk" if meta.storage_engine == "HOLODESK" else (
            "ORC ACID" if meta.storage_engine == "ORC_ACID" else "Hive 非事务"
        )
        write_mode = str((options or {}).get("inceptor_write_mode") or "auto").lower()

        if not p.is_partitioned:
            return f"{eng} 非分区表 (DELETE + INSERT)"
        if p.strategy == "hive_single" and p.date_col_is_partition_key:
            if write_mode == "acid_dml" and meta.is_transactional:
                return f"{eng} 单键分区 (ACID DELETE + INSERT)"
            return f"{eng} 单键分区 (原子 INSERT OVERWRITE)"
        if p.strategy == "hive_multi" and p.date_col_is_partition_key:
            is_first = bool(meta.extra.get("date_col_is_first_part_key"))
            if meta.is_transactional and (write_mode != "insert_overwrite" or not is_first):
                return f"{eng} 多键分区 (ACID DELETE + 动态分区 INSERT · 清除陈旧子分区)"
            if is_first and write_mode == "insert_overwrite":
                return f"{eng} 多键分区 (静态日+动态子分区 OVERWRITE)"
            return f"{eng} 多键分区 (DROP PARTITION + 动态分区 INSERT)"
        if p.strategy == "range" and p.date_col_is_partition_key:
            sim = p.clone()
            tags: List[str] = []
            for d in target_dates[:31]:
                try:
                    t, _ = self._plan_range_cleanup(meta, sim, d, options)
                except Exception:
                    t = "BLOCKED"
                if t not in tags:
                    tags.append(t)
            return f"{eng} Range 分区 ({' / '.join(tags[:3])})"
        if meta.is_transactional:
            return f"{eng} 分区表(非日期键 · ACID DELETE + 动态分区 INSERT)"
        return "阻断（无法执行）"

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
        write_mode = str((options or {}).get("inceptor_write_mode") or "auto").lower()

        src_pred = self.format_date_predicate(dcol.name, source_date, fmt, dcol.raw_type)
        tgt_pred = self.format_date_predicate(dcol.name, target_date, fmt, dcol.raw_type)
        tgt_part_lit = self.format_partition_bound_literal(target_date, fmt, dcol.raw_type)

        reg_col_names: List[str] = list(meta.extra.get("regular_columns") or [c.name for c in meta.columns if not c.is_partition_key])
        hive_part_names: List[str] = list(meta.extra.get("hive_part_columns") or [])

        # 场景 1：单键 Hive / 单值分区表且分区键即为日期列
        if live_part_info.strategy == "hive_single" and live_part_info.date_col_is_partition_key:
            if not reg_col_names:
                raise RuntimeError(f"单键分区表 [{fq}] 未解析到普通业务列，无法安全构造 PARTITION INSERT")
            select_non_part = ", ".join(self.quote_ident(c) for c in reg_col_names)
            prep = self._build_session_prep_steps(options, need_dynamic_partition=False)
            if write_mode == "acid_dml" and meta.is_transactional:
                return prep + [
                    DayStepAction(
                        phase="CLEANUP",
                        action_type="DELETE",
                        sql=f"DELETE FROM {fq} WHERE {tgt_pred}",
                        description=f"ACID 删除目标分区日 {target_date.isoformat()} 数据",
                    ),
                    DayStepAction(
                        phase="INSERT",
                        action_type="INSERT",
                        sql=(
                            f"INSERT INTO TABLE {fq} PARTITION ({self.quote_ident(dcol.name)}={tgt_part_lit}) "
                            f"SELECT {select_non_part} FROM {fq} WHERE {src_pred}"
                        ),
                        description=f"写入目标分区 {dcol.name}={target_date.isoformat()}",
                    ),
                ]
            return prep + [
                DayStepAction(
                    phase="OVERWRITE",
                    action_type="INSERT_OVERWRITE",
                    sql=(
                        f"INSERT OVERWRITE TABLE {fq} PARTITION ({self.quote_ident(dcol.name)}={tgt_part_lit}) "
                        f"SELECT {select_non_part} FROM {fq} WHERE {src_pred}"
                    ),
                    description=f"原子覆写目标单键分区 {dcol.name}={target_date.isoformat()}",
                )
            ]

        # 场景 2：多键 Hive 分区表且日期列在分区键中
        if live_part_info.strategy == "hive_multi" and live_part_info.date_col_is_partition_key:
            if not reg_col_names:
                raise RuntimeError(f"多键分区表 [{fq}] 未解析到普通业务列，无法安全构造动态分区 INSERT")
            is_first = bool(meta.extra.get("date_col_is_first_part_key"))
            prep = self._build_session_prep_steps(options, need_dynamic_partition=True)
            other_part_cols = [c for c in hive_part_names if c.lower() != dcol.name.lower()]
            select_reg = [self.quote_ident(c) for c in reg_col_names]

            # 事务表 (ORC ACID / Holodesk) 默认走 ACID DELETE + 动态分区 INSERT，彻底清除目标日下陈旧/孤儿二级子分区
            if meta.is_transactional and (write_mode != "insert_overwrite" or not is_first):
                if is_first:
                    part_spec = ", ".join(
                        [f"{self.quote_ident(dcol.name)}={tgt_part_lit}"] + [self.quote_ident(c) for c in other_part_cols]
                    )
                    select_all = ", ".join(select_reg + [self.quote_ident(c) for c in other_part_cols])
                else:
                    part_spec = ", ".join(self.quote_ident(c) for c in hive_part_names)
                    part_selects = [
                        self.format_target_date_select_expr(c, source_date, target_date, fmt, dcol.raw_type)
                        if c.lower() == dcol.name.lower()
                        else self.quote_ident(c)
                        for c in hive_part_names
                    ]
                    select_all = ", ".join(select_reg + part_selects)
                return prep + [
                    DayStepAction(
                        phase="CLEANUP",
                        action_type="DELETE",
                        sql=f"DELETE FROM {fq} WHERE {tgt_pred}",
                        description=f"ACID 删除多键分区表目标日 {target_date.isoformat()} 全部子分区数据",
                    ),
                    DayStepAction(
                        phase="INSERT",
                        action_type="INSERT",
                        sql=f"INSERT INTO TABLE {fq} PARTITION ({part_spec}) SELECT {select_all} FROM {fq} WHERE {src_pred}",
                        description=f"动态分区写入目标日 {target_date.isoformat()}",
                    ),
                ]

            # 仅当用户显式强制 insert_overwrite 且日期列为首键时走静态日+动态子分区 OVERWRITE
            if is_first and write_mode == "insert_overwrite":
                part_spec = ", ".join(
                    [f"{self.quote_ident(dcol.name)}={tgt_part_lit}"] + [self.quote_ident(c) for c in other_part_cols]
                )
                select_all = ", ".join(select_reg + [self.quote_ident(c) for c in other_part_cols])
                return prep + [
                    DayStepAction(
                        phase="OVERWRITE",
                        action_type="INSERT_OVERWRITE",
                        sql=f"INSERT OVERWRITE TABLE {fq} PARTITION ({part_spec}) SELECT {select_all} FROM {fq} WHERE {src_pred}",
                        description=f"静态日+动态子分区覆写 {target_date.isoformat()}",
                    )
                ]

            # 非事务多键分区：统一先 DROP 目标日下全部子分区（消除源日缺少某子分区值导致的脏残留），再动态分区 INSERT
            if is_first:
                part_spec = ", ".join(
                    [f"{self.quote_ident(dcol.name)}={tgt_part_lit}"] + [self.quote_ident(c) for c in other_part_cols]
                )
                select_all = ", ".join(select_reg + [self.quote_ident(c) for c in other_part_cols])
            else:
                part_spec = ", ".join(self.quote_ident(c) for c in hive_part_names)
                part_selects = [
                    self.format_target_date_select_expr(c, source_date, target_date, fmt, dcol.raw_type)
                    if c.lower() == dcol.name.lower()
                    else self.quote_ident(c)
                    for c in hive_part_names
                ]
                select_all = ", ".join(select_reg + part_selects)
            return prep + [
                DayStepAction(
                    phase="CLEANUP",
                    action_type="DROP_PARTITION",
                    sql=f"ALTER TABLE {fq} DROP IF EXISTS PARTITION ({self.quote_ident(dcol.name)}={tgt_part_lit})",
                    description=f"删除目标日 {target_date.isoformat()} 全部相关子分区防残留",
                ),
                DayStepAction(
                    phase="INSERT",
                    action_type="INSERT",
                    sql=f"INSERT INTO TABLE {fq} PARTITION ({part_spec}) SELECT {select_all} FROM {fq} WHERE {src_pred}",
                    description=f"动态分区写入目标日 {target_date.isoformat()}",
                ),
            ]

        # 场景 3：Range 分区表（ORC ACID 或 ArgoDB Holodesk）
        if live_part_info.strategy == "range" and live_part_info.date_col_is_partition_key:
            prep = self._build_session_prep_steps(options, need_dynamic_partition=False)
            _, cleanup_steps = self._plan_range_cleanup(meta, live_part_info, target_date, options)
            cols = self.get_insertable_columns(meta)
            col_names_sql = ", ".join(self.quote_ident(c.name) for c in cols)
            select_sql = ", ".join(
                self.format_target_date_select_expr(c.name, source_date, target_date, fmt, c.raw_type)
                if c.name == dcol.name
                else self.quote_ident(c.name)
                for c in cols
            )
            return prep + cleanup_steps + [
                DayStepAction(
                    phase="INSERT",
                    action_type="INSERT",
                    sql=f"INSERT INTO {fq} ({col_names_sql}) SELECT {select_sql} FROM {fq} WHERE {src_pred}",
                    description=f"写入 Range 分区表目标日 {target_date.isoformat()}",
                )
            ]

        # 场景 4：ORC ACID / ArgoDB Holodesk 非分区表，或按非日期列 Hive 分区的事务表
        if not meta.is_transactional:
            raise RuntimeError("非 ACID 非日期分区 Inceptor 表不支持 DELETE，已阻断")

        if hive_part_names:
            # 表按其他列（非日期列）Hive 分区：须带动态 PARTITION (...) 子句
            prep = self._build_session_prep_steps(options, need_dynamic_partition=True)
            reg_selects = [
                self.format_target_date_select_expr(c, source_date, target_date, fmt, dcol.raw_type)
                if c.lower() == dcol.name.lower()
                else self.quote_ident(c)
                for c in reg_col_names
            ]
            part_spec = ", ".join(self.quote_ident(c) for c in hive_part_names)
            select_all = ", ".join(reg_selects + [self.quote_ident(c) for c in hive_part_names])
            return prep + [
                DayStepAction(
                    phase="CLEANUP",
                    action_type="DELETE",
                    sql=f"DELETE FROM {fq} WHERE {tgt_pred}",
                    description=f"ACID 删除目标日 {target_date.isoformat()} 数据",
                ),
                DayStepAction(
                    phase="INSERT",
                    action_type="INSERT",
                    sql=f"INSERT INTO TABLE {fq} PARTITION ({part_spec}) SELECT {select_all} FROM {fq} WHERE {src_pred}",
                    description=f"保留原分区键并写入目标日 {target_date.isoformat()}",
                ),
            ]

        # 纯非分区 ORC ACID / ArgoDB Holodesk 表
        prep = self._build_session_prep_steps(options, need_dynamic_partition=False)
        return prep + self.build_standard_delete_insert_steps(meta, source_date, target_date)
