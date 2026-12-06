"""多数据库方言、严格日期解析与分区安全边界单元测试 (tests/test_dialects.py)."""

from __future__ import annotations

import datetime
import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SDK_DIR = os.environ.get("DATAOG_SDK_DIR", "").strip() or os.path.join(_ROOT, ".dataog_sdk")
if _SDK_DIR not in sys.path:
    sys.path.insert(0, _SDK_DIR)

import dev_host

dev_host.install_dev_platform()
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from backend.db_session import ManagedDbSession, adapt_sql_placeholders
from backend.dialects.base import (
    ColumnMeta,
    DateFormatKind,
    PartitionInfo,
    PartitionRangeItem,
    TableInspectMeta,
    parse_pg_array_text,
    parse_single_date,
    parse_target_dates,
    pattern_matches,
    try_parse_boundary_date,
)
from backend.dialects.dws import DwsDialectAdapter
from backend.dialects.factory import create_dialect_adapter, normalize_db_type
from backend.dialects.generic import MysqlStyleDialectAdapter, OracleStyleDialectAdapter
from backend.dialects.inceptor import (
    InceptorDialectAdapter,
    parse_describe_formatted_rows,
    parse_inceptor_create_table_range_partitions,
)
from backend.dialects.postgresql import PostgresDialectAdapter


class TestDateAndPatternParsing(unittest.TestCase):
    def test_strict_single_date_parsing(self) -> None:
        self.assertEqual(parse_single_date("2026-03-01"), datetime.date(2026, 3, 1))
        self.assertEqual(parse_single_date("20260301"), datetime.date(2026, 3, 1))
        self.assertEqual(parse_single_date("2026/3/1"), datetime.date(2026, 3, 1))
        self.assertEqual(parse_single_date("2026.03.05"), datetime.date(2026, 3, 5))

        for bad in ("", "2026-02-30", "20260229", "2026-13-01", "202631", "not-a-date"):
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                parse_single_date(bad)

    def test_target_dates_range_swap_dedup_and_cap(self) -> None:
        p = parse_target_dates("2026-03-05 ~ 2026-03-03, 2026-03-01, 2026-03-04")
        self.assertEqual(
            p.dates,
            [
                datetime.date(2026, 3, 1),
                datetime.date(2026, 3, 3),
                datetime.date(2026, 3, 4),
                datetime.date(2026, 3, 5),
            ],
        )
        self.assertEqual(len(p.swapped_ranges), 1)
        self.assertEqual(p.total_days, 4)

        with self.assertRaises(ValueError):
            parse_target_dates("2026-01-01 ~ 2026-06-01", max_days=90)

    def test_pattern_underscore_safety(self) -> None:
        # 默认转义下划线：避免 fact_tx_% 误匹配 factXtxY
        self.assertTrue(pattern_matches("fact_tx_daily", "fact_tx_%", escape_underscore=True))
        self.assertFalse(pattern_matches("factXtxYdaily", "fact_tx_%", escape_underscore=True))
        # 精确表名不含通配符
        self.assertTrue(pattern_matches("fact_a", "fact_a", escape_underscore=True))
        self.assertFalse(pattern_matches("factXa", "fact_a", escape_underscore=True))
        # 关闭转义后兼容 SQL LIKE _
        self.assertTrue(pattern_matches("factXa", "fact_a", escape_underscore=False))

    def test_parse_pg_array_text(self) -> None:
        self.assertEqual(parse_pg_array_text(["2026-03-02"]), ["2026-03-02"])
        self.assertEqual(parse_pg_array_text('{"2026-03-02 00:00:00"}'), ["2026-03-02 00:00:00"])
        self.assertEqual(parse_pg_array_text("{MAXVALUE}"), ["MAXVALUE"])

    def test_sql_placeholder_adaptation(self) -> None:
        sql = "SELECT * FROM t WHERE a = %s AND b LIKE '%s?' AND c = %s"
        self.assertEqual(
            adapt_sql_placeholders(sql, "qmark"),
            "SELECT * FROM t WHERE a = ? AND b LIKE '%s?' AND c = ?",
        )
        self.assertEqual(
            adapt_sql_placeholders(sql, "numeric"),
            "SELECT * FROM t WHERE a = :1 AND b LIKE '%s?' AND c = :2",
        )
        sql_q = "SELECT * FROM t WHERE a = ? AND b = 'it''s ? ok' AND c = ?"
        self.assertEqual(
            adapt_sql_placeholders(sql_q, "pyformat"),
            "SELECT * FROM t WHERE a = %s AND b = 'it''s ? ok' AND c = %s",
        )


class TestDwsDialectAndSplit(unittest.TestCase):
    def _make_dws_meta(
        self,
        *,
        col_type: str = "character(8)",
        fmt: DateFormatKind = DateFormatKind.YYYYMMDD,
        pinfo: PartitionInfo,
        compat: str = "ORA",
    ) -> Tuple[DwsDialectAdapter, TableInspectMeta]:
        adapter = DwsDialectAdapter(db_type="DWS", default_schema="rdam")
        adapter.sql_compatibility = compat
        dcol = ColumnMeta(name="biz_dt", raw_type=col_type, ordinal=1, is_partition_key=pinfo.date_col_is_partition_key)
        meta = TableInspectMeta(
            schema_name="rdam",
            table_name="fact_bal",
            columns=[dcol, ColumnMeta(name="acct_id", raw_type="varchar(32)", ordinal=2), ColumnMeta(name="amt", raw_type="numeric(18,2)", ordinal=3)],
            date_column=dcol,
            detected_date_format=fmt,
            partition_info=pinfo,
            sql_compatibility=compat,
        )
        return adapter, meta

    def test_char8_type_inference_fix(self) -> None:
        adapter = DwsDialectAdapter(db_type="DWS")
        fmt1, amb1 = adapter.infer_date_format_from_type("character(8)")
        fmt2, amb2 = adapter.infer_date_format_from_type("character varying(8)")
        self.assertEqual((fmt1, amb1), (DateFormatKind.YYYYMMDD, False))
        self.assertEqual((fmt2, amb2), (DateFormatKind.YYYYMMDD, False))

    def test_dws_ora_timestamp_range_expression(self) -> None:
        pinfo = PartitionInfo()
        adapter, meta = self._make_dws_meta(
            col_type="date", fmt=DateFormatKind.TIMESTAMP_RANGE, pinfo=pinfo, compat="ORA"
        )
        steps = adapter.build_day_steps(
            meta, pinfo.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 4), {}
        )
        self.assertEqual(steps[0].action_type, "DELETE")
        self.assertIn(">= TIMESTAMP '2026-03-04 00:00:00'", steps[0].sql)
        self.assertIn("< TIMESTAMP '2026-03-05 00:00:00'", steps[0].sql)
        self.assertIn("INTERVAL '3 days'", steps[1].sql)
        self.assertIn("CAST(", steps[1].sql)

    def test_dws_exact_single_day_truncate_with_gpi(self) -> None:
        pinfo = PartitionInfo(
            is_partitioned=True,
            strategy="range",
            partition_keys=["biz_dt"],
            date_col_is_partition_key=True,
            has_global_index=True,
            partitions=[
                PartitionRangeItem(name="p_20260301", lower_bound_date=None, upper_bound_date=datetime.date(2026, 3, 2)),
                PartitionRangeItem(name="p_20260302", lower_bound_date=datetime.date(2026, 3, 2), upper_bound_date=datetime.date(2026, 3, 3)),
            ],
        )
        adapter, meta = self._make_dws_meta(pinfo=pinfo)
        live = pinfo.clone()
        steps = adapter.build_day_steps(
            meta, live, datetime.date(2026, 3, 1), datetime.date(2026, 3, 2), {"update_global_index": True}
        )
        self.assertEqual(steps[0].action_type, "TRUNCATE_PARTITION")
        self.assertIn('TRUNCATE PARTITION "p_20260302" UPDATE GLOBAL INDEX', steps[0].sql)
        self.assertEqual(steps[1].action_type, "INSERT")

    def test_dws_coarse_monthly_partition_falls_back_to_delete_by_default(self) -> None:
        pinfo = PartitionInfo(
            is_partitioned=True,
            strategy="range",
            partition_keys=["biz_dt"],
            date_col_is_partition_key=True,
            partitions=[
                PartitionRangeItem(name="p_202602", lower_bound_date=datetime.date(2026, 2, 1), upper_bound_date=datetime.date(2026, 3, 1)),
                PartitionRangeItem(name="p_202603", lower_bound_date=datetime.date(2026, 3, 1), upper_bound_date=datetime.date(2026, 4, 1)),
            ],
        )
        adapter, meta = self._make_dws_meta(pinfo=pinfo)
        # 默认 auto_maxvalue_and_gap 不拆碎月分区，安全降级为 DELETE
        steps = adapter.build_day_steps(
            meta, pinfo.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 10), {"split_partition_mode": "auto_maxvalue_and_gap"}
        )
        self.assertEqual(steps[0].action_type, "DELETE")
        self.assertNotIn("TRUNCATE", steps[0].sql)

        # 当用户显式开启 always_split 时，强制执行两步 SPLIT + TRUNCATE
        steps_split = adapter.build_day_steps(
            meta, pinfo.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 10), {"split_partition_mode": "always_split"}
        )
        actions = [s.action_type for s in steps_split]
        self.assertEqual(actions, ["SPLIT_PARTITION", "SPLIT_PARTITION", "TRUNCATE_PARTITION", "INSERT"])

    def test_dws_maxvalue_split_evolution_across_consecutive_days(self) -> None:
        pinfo = PartitionInfo(
            is_partitioned=True,
            strategy="range",
            partition_keys=["biz_dt"],
            date_col_is_partition_key=True,
            has_maxvalue_partition=True,
            has_global_index=True,
            partitions=[
                PartitionRangeItem(name="p_20260301", lower_bound_date=None, upper_bound_date=datetime.date(2026, 3, 2)),
                PartitionRangeItem(name="p_max", lower_bound_date=datetime.date(2026, 3, 2), upper_bound_date=None, is_maxvalue=True),
            ],
        )
        adapter, meta = self._make_dws_meta(pinfo=pinfo)
        live = pinfo.clone()
        opts = {"split_partition_mode": "auto_maxvalue_and_gap", "update_global_index": True}

        # 第 1 天 2026-03-05（距离 03-02 有空洞）-> 2 次 SPLIT + TRUNCATE + INSERT
        s1 = adapter.build_day_steps(meta, live, datetime.date(2026, 3, 1), datetime.date(2026, 3, 5), opts)
        self.assertEqual([s.action_type for s in s1], ["SPLIT_PARTITION", "SPLIT_PARTITION", "TRUNCATE_PARTITION", "INSERT"])
        self.assertIn("AT ('20260305')", s1[0].sql)
        self.assertIn("AT ('20260306')", s1[1].sql)
        self.assertIn("UPDATE GLOBAL INDEX", s1[0].sql)
        self.assertIn('TRUNCATE PARTITION "p_20260305"', s1[2].sql)

        # 第 2 天 2026-03-06（紧贴 p_max 新下界 03-06！）-> 只需 1 次 SPLIT + TRUNCATE + INSERT
        s2 = adapter.build_day_steps(meta, live, datetime.date(2026, 3, 1), datetime.date(2026, 3, 6), opts)
        self.assertEqual([s.action_type for s in s2], ["SPLIT_PARTITION", "TRUNCATE_PARTITION", "INSERT"])
        self.assertIn("AT ('20260307')", s2[0].sql)
        self.assertIn('TRUNCATE PARTITION "p_20260306"', s2[1].sql)

        # 第 3 天 2026-03-07 -> 同样只需 1 次 SPLIT
        s3 = adapter.build_day_steps(meta, live, datetime.date(2026, 3, 1), datetime.date(2026, 3, 7), opts)
        self.assertEqual([s.action_type for s in s3], ["SPLIT_PARTITION", "TRUNCATE_PARTITION", "INSERT"])

        # 确认内存分区名无重名且尾部仍保留 p_max
        names = [p.name for p in live.partitions]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(live.partitions[-1].name, "p_max")
        self.assertTrue(live.partitions[-1].is_maxvalue)

    def test_dws_gap_split_and_interval_no_manual_add(self) -> None:
        # 历史空洞分区：p_0310 覆盖 [2026-03-02, 2026-03-11)，目标 2026-03-10（贴上界）-> 1 次 SPLIT
        gap_info = PartitionInfo(
            is_partitioned=True,
            strategy="range",
            partition_keys=["biz_dt"],
            date_col_is_partition_key=True,
            partitions=[
                PartitionRangeItem(name="p_20260301", lower_bound_date=None, upper_bound_date=datetime.date(2026, 3, 2)),
                PartitionRangeItem(name="p_20260310", lower_bound_date=datetime.date(2026, 3, 2), upper_bound_date=datetime.date(2026, 3, 11)),
            ],
        )
        adapter, meta = self._make_dws_meta(pinfo=gap_info)
        s_gap = adapter.build_day_steps(meta, gap_info.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 10), {})
        self.assertEqual([s.action_type for s in s_gap], ["SPLIT_PARTITION", "TRUNCATE_PARTITION", "INSERT"])
        self.assertIn("AT ('20260310')", s_gap[0].sql)

        # Interval 分区缺失未来日 -> 直接 INSERT，绝不手动 ADD PARTITION
        iv_info = PartitionInfo(
            is_partitioned=True,
            strategy="interval",
            partition_keys=["biz_dt"],
            date_col_is_partition_key=True,
            partitions=[
                PartitionRangeItem(name="p_20260301", lower_bound_date=None, upper_bound_date=datetime.date(2026, 3, 2)),
            ],
        )
        _, meta_iv = self._make_dws_meta(pinfo=iv_info)
        s_iv = adapter.build_day_steps(meta_iv, iv_info.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 5), {})
        self.assertEqual([s.action_type for s in s_iv], ["INSERT"])


class TestPostgresDialect(unittest.TestCase):
    def test_pg_truncate_savepoint_and_default_guard(self) -> None:
        adapter = PostgresDialectAdapter(db_type="POSTGRESQL", default_schema="public")
        dcol = ColumnMeta(name="biz_dt", raw_type="date", ordinal=1, is_partition_key=True)
        gen_col = ColumnMeta(name="total_calc", raw_type="numeric", ordinal=3, is_generated=True)
        pinfo = PartitionInfo(
            is_partitioned=True,
            strategy="range",
            partition_keys=["biz_dt"],
            date_col_is_partition_key=True,
            has_default_partition=False,
            partitions=[
                PartitionRangeItem(
                    name="public.fact_p_20260302",
                    lower_bound_date=datetime.date(2026, 3, 2),
                    upper_bound_date=datetime.date(2026, 3, 3),
                )
            ],
        )
        meta = TableInspectMeta(
            schema_name="public",
            table_name="fact",
            columns=[dcol, ColumnMeta(name="val", raw_type="int", ordinal=2), gen_col],
            date_column=dcol,
            detected_date_format=DateFormatKind.DATE,
            partition_info=pinfo,
        )
        live = pinfo.clone()
        # 命中精确单日子分区 -> TRUNCATE TABLE 带 SAVEPOINT 降级保护，且剔除 generated 列
        s1 = adapter.build_day_steps(meta, live, datetime.date(2026, 3, 1), datetime.date(2026, 3, 2), {})
        self.assertEqual(s1[0].action_type, "TRUNCATE_PARTITION")
        self.assertTrue(s1[0].use_savepoint)
        self.assertIn("DELETE FROM", s1[0].fallback_sql)
        self.assertNotIn("total_calc", s1[1].sql)

        # 缺失子分区且无 DEFAULT -> CREATE TABLE ... PARTITION OF
        s2 = adapter.build_day_steps(meta, live, datetime.date(2026, 3, 1), datetime.date(2026, 3, 3), {})
        self.assertEqual(s2[0].action_type, "CREATE_PARTITION")
        self.assertIn("PARTITION OF", s2[0].sql)

        # 若存在 DEFAULT 分区 -> 缺失子分区安全降级 DELETE
        live.has_default_partition = True
        s3 = adapter.build_day_steps(meta, live, datetime.date(2026, 3, 1), datetime.date(2026, 3, 4), {})
        self.assertEqual(s3[0].action_type, "DELETE")


class TestInceptorAndArgoDbDialect(unittest.TestCase):
    def test_parse_describe_formatted_orc_acid_and_holodesk(self) -> None:
        orc_rows = [
            ("# col_name", "data_type", "comment"),
            ("acct_id", "string", ""),
            ("bal", "decimal(18,2)", ""),
            ("# Partition Information", "", ""),
            ("# col_name", "data_type", "comment"),
            ("biz_dt", "varchar(8)", ""),
            ("# Detailed Table Information", "", ""),
            ("Table Type:", "MANAGED_TABLE", ""),
            ("Table Parameters:", "", ""),
            ("", "transactional", "true"),
            ("# Storage Information", "", ""),
            ("InputFormat:", "org.apache.hadoop.hive.ql.io.orc.OrcInputFormat", ""),
        ]
        parsed = parse_describe_formatted_rows(orc_rows)
        self.assertEqual([c.name for c in parsed["regular_cols"]], ["acct_id", "bal"])
        self.assertEqual([c.name for c in parsed["hive_part_cols"]], ["biz_dt"])
        self.assertEqual(parsed["table_params"].get("transactional"), "true")

        ddl = """
        CREATE TABLE `dw`.`argodb_fact` (`biz_dt` string, `amt` double)
        PARTITIONED BY RANGE (`biz_dt`) (
            PARTITION p_20260301 VALUES LESS THAN ('20260302'),
            PARTITION p_max VALUES LESS THAN (MAXVALUE)
        ) STORED AS HOLODESK
        """
        rkeys, ritems = parse_inceptor_create_table_range_partitions(ddl)
        self.assertEqual(rkeys, ["biz_dt"])
        self.assertEqual(len(ritems), 2)
        self.assertEqual(ritems[0].upper_bound_date, datetime.date(2026, 3, 2))
        self.assertTrue(ritems[1].is_maxvalue)

    def test_inceptor_orc_acid_single_and_multi_key_and_non_date_part(self) -> None:
        adapter = InceptorDialectAdapter(db_type="INCEPTOR", default_schema="dw")
        dcol = ColumnMeta(name="biz_dt", raw_type="varchar(8)", ordinal=3, is_partition_key=True)
        meta_single = TableInspectMeta(
            schema_name="dw",
            table_name="orc_part_tbl",
            storage_engine="ORC_ACID",
            is_transactional=True,
            columns=[ColumnMeta("id", "string", 1), ColumnMeta("amt", "double", 2), dcol],
            date_column=dcol,
            detected_date_format=DateFormatKind.YYYYMMDD,
            partition_info=PartitionInfo(
                is_partitioned=True, strategy="hive_single", partition_keys=["biz_dt"], date_col_is_partition_key=True
            ),
            extra={"regular_columns": ["id", "amt"], "hive_part_columns": ["biz_dt"], "date_col_is_first_part_key": True},
        )
        # 默认单键分区走原子 INSERT OVERWRITE（SELECT 不含分区列）
        s_ow = adapter.build_day_steps(
            meta_single, meta_single.partition_info.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 2),
            {"inceptor_txn_type": "inceptor"},
        )
        self.assertEqual([s.action_type for s in s_ow], ["SET_SESSION", "INSERT_OVERWRITE"])
        self.assertIn("SET transaction.type=inceptor", s_ow[0].sql)
        self.assertIn("INSERT OVERWRITE TABLE `dw`.`orc_part_tbl` PARTITION (`biz_dt`='20260302') SELECT `id`, `amt`", s_ow[1].sql)

        # 显式切换 ACID DML -> DELETE + INSERT INTO
        s_acid = adapter.build_day_steps(
            meta_single, meta_single.partition_info.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 2),
            {"inceptor_write_mode": "acid_dml"},
        )
        self.assertEqual([s.action_type for s in s_acid], ["DELETE", "INSERT"])

        # 多键分区且日期列在第二位 (org_code, biz_dt) -> 动态分区 + ACID DELETE + INSERT
        meta_multi = TableInspectMeta(
            schema_name="dw",
            table_name="orc_multi_tbl",
            storage_engine="ORC_ACID",
            is_transactional=True,
            columns=[ColumnMeta("id", "string", 1), ColumnMeta("org_code", "string", 2, is_partition_key=True), dcol],
            date_column=dcol,
            detected_date_format=DateFormatKind.YYYYMMDD,
            partition_info=PartitionInfo(
                is_partitioned=True, strategy="hive_multi", partition_keys=["org_code", "biz_dt"], date_col_is_partition_key=True
            ),
            extra={"regular_columns": ["id"], "hive_part_columns": ["org_code", "biz_dt"], "date_col_is_first_part_key": False},
        )
        s_multi = adapter.build_day_steps(
            meta_multi, meta_multi.partition_info.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 2), {}
        )
        self.assertIn("SET hive.exec.dynamic.partition=true", s_multi[0].sql)
        self.assertEqual(s_multi[-2].action_type, "DELETE")
        self.assertIn("PARTITION (`org_code`, `biz_dt`) SELECT `id`, `org_code`, '20260302'", s_multi[-1].sql)

        # ORC ACID 按非日期列分区 -> 必须带动态 PARTITION (`org_code`)
        dcol_reg = ColumnMeta(name="biz_dt", raw_type="varchar(8)", ordinal=2, is_partition_key=False)
        meta_non_date_p = TableInspectMeta(
            schema_name="dw",
            table_name="orc_org_part",
            storage_engine="ORC_ACID",
            is_transactional=True,
            columns=[ColumnMeta("id", "string", 1), dcol_reg, ColumnMeta("org_code", "string", 3, is_partition_key=True)],
            date_column=dcol_reg,
            detected_date_format=DateFormatKind.YYYYMMDD,
            partition_info=PartitionInfo(
                is_partitioned=True, strategy="hive_single", partition_keys=["org_code"], date_col_is_partition_key=False
            ),
            extra={"regular_columns": ["id", "biz_dt"], "hive_part_columns": ["org_code"]},
        )
        s_ndp = adapter.build_day_steps(
            meta_non_date_p, meta_non_date_p.partition_info.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 2), {}
        )
        self.assertIn("PARTITION (`org_code`) SELECT `id`, '20260302', `org_code`", s_ndp[-1].sql)

    def test_argodb_holodesk_range_and_xinchuang_routing(self) -> None:
        argo = create_dialect_adapter("ARGODB", default_schema="dw")
        self.assertEqual(argo.capabilities.dialect_id, "ARGODB")
        self.assertFalse(argo.capabilities.rowcount_reliable)
        self.assertEqual(argo.capabilities.default_commit_mode, "per_day")

        for raw, expected in (
            ("gaussdb_dws", "DWS"),
            ("opengauss", "DWS"),
            ("kingbase_pg", "POSTGRESQL"),
            ("dm8", "DM8"),
            ("kingbase_ora", "KINGBASE_ORA"),
            ("doris", "DORIS"),
            ("starrocks", "STARROCKS"),
        ):
            self.assertEqual(normalize_db_type(raw), expected)

    def test_inceptor_range_truncate_fallback_external_and_multi_key_stale_guard(self) -> None:
        adapter = InceptorDialectAdapter(db_type="INCEPTOR", default_schema="dw")
        dcol = ColumnMeta(name="biz_dt", raw_type="varchar(8)", ordinal=1, is_partition_key=True)

        # 1. Managed Range ORC ACID 精确单日分区 -> TRUNCATE TABLE ... PARTITION (...) 且挂接 ACID DELETE 兜底
        pinfo_r = PartitionInfo(
            is_partitioned=True,
            strategy="range",
            partition_keys=["biz_dt"],
            date_col_is_partition_key=True,
            partitions=[
                PartitionRangeItem(name="p_20260301", lower_bound_date=None, upper_bound_date=datetime.date(2026, 3, 2)),
                PartitionRangeItem(name="p_20260302", lower_bound_date=datetime.date(2026, 3, 2), upper_bound_date=datetime.date(2026, 3, 3)),
            ],
        )
        meta_range = TableInspectMeta(
            schema_name="dw",
            table_name="argo_range",
            object_type="TABLE",
            storage_engine="HOLODESK",
            is_transactional=True,
            columns=[dcol, ColumnMeta("amt", "double", 2)],
            date_column=dcol,
            detected_date_format=DateFormatKind.YYYYMMDD,
            partition_info=pinfo_r,
        )
        sr = adapter.build_day_steps(meta_range, pinfo_r.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 2), {})
        self.assertEqual(sr[0].action_type, "TRUNCATE_PARTITION")
        self.assertIn("TRUNCATE TABLE `dw`.`argo_range` PARTITION (`p_20260302`)", sr[0].sql)
        self.assertIn("DELETE FROM `dw`.`argo_range`", sr[0].fallback_sql)

        # 2. EXTERNAL_TABLE Range 分区禁止 TRUNCATE -> 事务表安全降级 ACID DELETE
        meta_range.object_type = "EXTERNAL_TABLE"
        sr_ext = adapter.build_day_steps(meta_range, pinfo_r.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 2), {})
        self.assertEqual(sr_ext[0].action_type, "DELETE")
        self.assertNotIn("TRUNCATE", sr_ext[0].sql)

        # 3. 多键 Hive 分区且日期为首键 (biz_dt, org_code) -> 事务表默认走 ACID DELETE + 动态分区 INSERT 防陈旧子分区残留
        meta_multi_first = TableInspectMeta(
            schema_name="dw",
            table_name="orc_multi_first",
            storage_engine="ORC_ACID",
            is_transactional=True,
            columns=[ColumnMeta("id", "string", 1), dcol, ColumnMeta("org_code", "string", 3, is_partition_key=True)],
            date_column=dcol,
            detected_date_format=DateFormatKind.YYYYMMDD,
            partition_info=PartitionInfo(
                is_partitioned=True, strategy="hive_multi", partition_keys=["biz_dt", "org_code"], date_col_is_partition_key=True
            ),
            extra={"regular_columns": ["id"], "hive_part_columns": ["biz_dt", "org_code"], "date_col_is_first_part_key": True},
        )
        smf = adapter.build_day_steps(
            meta_multi_first, meta_multi_first.partition_info.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 2), {}
        )
        self.assertEqual([s.action_type for s in smf[-2:]], ["DELETE", "INSERT"])

        # 非事务多键分区且日期为首键 -> 必须先 DROP IF EXISTS PARTITION 再 INSERT 防陈旧子分区残留
        meta_multi_first.is_transactional = False
        meta_multi_first.storage_engine = "HIVE_NON_ACID"
        smf_non = adapter.build_day_steps(
            meta_multi_first, meta_multi_first.partition_info.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 2), {}
        )
        self.assertEqual([s.action_type for s in smf_non[-2:]], ["DROP_PARTITION", "INSERT"])
        self.assertIn("DROP IF EXISTS PARTITION (`biz_dt`='20260302')", smf_non[-2].sql)

        # 4. parse_describe_formatted_rows 支持 # Range Partition Information 列类型与移位 Table Parameters
        shifted_rows = [
            ("# col_name", "data_type", "comment"),
            ("id", "string", ""),
            ("# Range Partition Information", "", ""),
            ("# col_name", "data_type", "comment"),
            ("biz_dt", "varchar(8)", ""),
            ("# Detailed Table Information", "", ""),
            ("Table Type:", "MANAGED_TABLE", ""),
            ("transactional", "true", ""),
        ]
        p_shifted = parse_describe_formatted_rows(shifted_rows)
        self.assertEqual(p_shifted["table_params"].get("transactional"), "true")
        self.assertEqual([c.name for c in p_shifted["range_part_col_metas"]], ["biz_dt"])


class TestRegressionFixes(unittest.TestCase):
    def test_pg_transaction_poisoning_and_autocommit_recovery(self) -> None:
        """模拟真实 psycopg2 严格事务状态机：验证 probe 失败不污染事务，切换 autocommit 不报 set_session 错误."""

        class FakePsycopg2Cursor:
            def __init__(self, conn: "FakePsycopg2Conn") -> None:
                self._conn = conn
                self.description = [("v",)]
                self.rowcount = 0
                self._rows = []

            def execute(self, sql: str, params=None) -> None:
                _ = params
                if self._conn.in_error:
                    raise RuntimeError("current transaction is aborted, commands ignored until end of transaction block")
                if not self._conn._autocommit:
                    self._conn.in_trans = True
                if "FAIL_PROBE" in sql:
                    if not self._conn._autocommit:
                        self._conn.in_error = True
                    raise RuntimeError("simulated syntax/catalog error")
                self._rows = [("OK",)]

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def fetchall(self):
                return list(self._rows)

            def close(self) -> None:
                pass

        class FakePsycopg2Conn:
            def __init__(self) -> None:
                self._autocommit = False
                self.in_trans = False
                self.in_error = False
                self.rollbacks = 0

            @property
            def autocommit(self) -> bool:
                return self._autocommit

            @autocommit.setter
            def autocommit(self, val: bool) -> None:
                if self.in_trans:
                    raise RuntimeError("set_session cannot be used inside a transaction")
                self._autocommit = bool(val)

            def cursor(self):
                return FakePsycopg2Cursor(self)

            def commit(self) -> None:
                self.in_trans = False
                self.in_error = False

            def rollback(self) -> None:
                self.rollbacks += 1
                self.in_trans = False
                self.in_error = False

        raw = FakePsycopg2Conn()
        sess = ManagedDbSession(raw, db_type="DWS", writable=True, supports_savepoint=True)

        # 失败的 probe 必须自动回滚隐式事务，后续查询仍可成功
        self.assertIsNone(sess.probe_one("SELECT FAIL_PROBE"))
        self.assertFalse(raw.in_error)
        self.assertEqual(sess.query_scalar("SELECT 1"), "OK")
        self.assertTrue(raw.in_trans)

        # 切回 autocommit=True 之前自动清理隐式读事务，绝不报 set_session 错误
        self.assertTrue(sess.set_autocommit(True, strict=True))
        self.assertTrue(raw.autocommit)

        # 开启显式事务 -> 归还连接池前清理
        sess.begin()
        self.assertTrue(sess.in_transaction)
        sess.cleanup_for_pool()
        self.assertFalse(sess.in_transaction)
        self.assertFalse(raw.in_trans)

    def test_string_timestamp_range_sql_and_oracle_rownum_and_midnight_boundary(self) -> None:
        # 1. 字符串列存 TIMESTAMP_RANGE：所有方言必须生成字符比较与字符串前缀替换，禁止 TIMESTAMP 字面量与 + INTERVAL
        dcol_str = ColumnMeta(name="tx_time", raw_type="character varying(24)", ordinal=1)
        meta_str = TableInspectMeta(
            schema_name="rdam",
            table_name="fact_str_ts",
            columns=[dcol_str, ColumnMeta("id", "varchar(16)", 2)],
            date_column=dcol_str,
            detected_date_format=DateFormatKind.TIMESTAMP_RANGE,
        )
        dws = DwsDialectAdapter(db_type="DWS", default_schema="rdam")
        dws.sql_compatibility = "ORA"
        s_dws = dws.build_day_steps(meta_str, PartitionInfo(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 4), {})
        self.assertNotIn("TIMESTAMP '", s_dws[0].sql)
        self.assertNotIn("INTERVAL", s_dws[1].sql)
        self.assertIn("'2026-03-04' || SUBSTR(\"tx_time\", 11)", s_dws[1].sql)

        inc = InceptorDialectAdapter(db_type="INCEPTOR", default_schema="dw")
        s_inc = inc.build_day_steps(meta_str, PartitionInfo(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 4), {})
        self.assertNotIn("CAST(", s_inc[0].sql)
        self.assertIn("CONCAT('2026-03-04', SUBSTR(`tx_time`, 11))", s_inc[1].sql)

        ora = OracleStyleDialectAdapter(db_type="DM8", default_schema="APP")
        s_ora = ora.build_day_steps(meta_str, PartitionInfo(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 4), {})
        self.assertNotIn("TO_TIMESTAMP", s_ora[0].sql)
        self.assertNotIn("NUMTODSINTERVAL", s_ora[1].sql)
        self.assertIn("ROWNUM = 1", ora.format_limit_one_query("SELECT 1 FROM T"))

        my = MysqlStyleDialectAdapter(db_type="MYSQL", default_schema="app")
        s_my = my.build_day_steps(meta_str, PartitionInfo(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 4), {})
        self.assertIn("CONCAT('2026-03-04', SUBSTR(`tx_time`, 11))", s_my[1].sql)

        # 2. 分区边界非零点时间（如 12:00:00）必须拒绝解析，防止误判为单日分区并 TRUNCATE
        self.assertIsNone(try_parse_boundary_date("2026-03-02 12:00:00"))
        self.assertIsNone(try_parse_boundary_date("2026-03-02 00:00:01"))
        self.assertEqual(try_parse_boundary_date("2026-03-02 00:00:00+08"), datetime.date(2026, 3, 2))
        self.assertEqual(try_parse_boundary_date("2026-03-02 00:00:00.000"), datetime.date(2026, 3, 2))

        # 3. PostgreSQL 超长表名子分区防 63 字节截断撞名
        pg = PostgresDialectAdapter(db_type="POSTGRESQL", default_schema="public")
        long_tbl = "dwd_fin_corp_loan_acct_daily_balance_snapshot_detail_version_2026"
        dcol_pg = ColumnMeta(name="biz_dt", raw_type="date", ordinal=1, is_partition_key=True)
        p_pg = PartitionInfo(is_partitioned=True, strategy="range", partition_keys=["biz_dt"], date_col_is_partition_key=True)
        meta_pg = TableInspectMeta(
            schema_name="public",
            table_name=long_tbl,
            columns=[dcol_pg, ColumnMeta("v", "int", 2)],
            date_column=dcol_pg,
            detected_date_format=DateFormatKind.DATE,
            partition_info=p_pg,
        )
        live_pg = p_pg.clone()
        pg.build_day_steps(meta_pg, live_pg, datetime.date(2026, 3, 1), datetime.date(2026, 3, 2), {})
        pg.build_day_steps(meta_pg, live_pg, datetime.date(2026, 3, 1), datetime.date(2026, 3, 3), {})
        child_names = [p.name.split(".", 1)[-1] for p in live_pg.partitions]
        self.assertEqual(len(set(child_names)), 2)
        for cn in child_names:
            self.assertLessEqual(len(cn.encode("utf-8")), 63)

    def test_inceptor_inspect_show_create_table_override_for_range_and_holodesk(self) -> None:
        """验证 DESCRIBE FORMATTED 将 Range 键归入 # Partition Information 且缺 StorageHandler 时，
        SHOW CREATE TABLE 仍能正确识别 HOLODESK 与 PARTITIONED BY RANGE，不误判为 hive_single / HIVE_NON_ACID."""

        class MockInceptorSession:
            def query_all(self, sql: str, params=None):
                _ = params
                if sql.startswith("DESCRIBE FORMATTED"):
                    return [
                        ("# col_name", "data_type", "comment"),
                        ("id", "string", ""),
                        ("amt", "double", ""),
                        ("# Partition Information", "", ""),
                        ("# col_name", "data_type", "comment"),
                        ("biz_dt", "varchar(8)", ""),
                        ("# Detailed Table Information", "", ""),
                        ("Table Type:", "MANAGED_TABLE", ""),
                        ("# Storage Information", "", ""),
                        ("InputFormat:", "org.apache.hadoop.mapred.SequenceFileInputFormat", ""),
                    ]
                return []

            def probe_all(self, sql: str, params=None):
                _ = params
                if sql.startswith("SHOW CREATE TABLE"):
                    return [
                        (
                            "CREATE TABLE `dw`.`argo_hybrid` (`id` string, `amt` double) "
                            "PARTITIONED BY RANGE (`biz_dt` varchar(8)) ("
                            "PARTITION p_20260301 VALUES LESS THAN ('20260302'), "
                            "PARTITION p_20260302 VALUES LESS THAN ('20260303')"
                            ") STORED AS HOLODESK",
                        )
                    ]
                return []

            def probe_one(self, sql: str, params=None):
                _ = (sql, params)
                return None

            def probe_scalar(self, sql: str, params=None, default=None):
                _ = (sql, params)
                return default

        adapter = InceptorDialectAdapter(db_type="INCEPTOR", default_schema="dw")
        meta = adapter.inspect_table(
            MockInceptorSession(),  # type: ignore[arg-type]
            "dw",
            "argo_hybrid",
            "biz_dt",
            datetime.date(2026, 3, 1),
            {},
        )
        self.assertEqual(meta.storage_engine, "HOLODESK")
        self.assertTrue(meta.is_transactional)
        self.assertEqual(meta.partition_info.strategy, "range")
        self.assertEqual(meta.partition_info.partition_keys, ["biz_dt"])
        self.assertEqual(meta.extra.get("hive_part_columns"), [])
        self.assertEqual(len(meta.blockers), 0)

        steps = adapter.build_day_steps(
            meta, meta.partition_info.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 2), {}
        )
        self.assertEqual(steps[0].action_type, "TRUNCATE_PARTITION")
        self.assertIn("TRUNCATE TABLE `dw`.`argo_hybrid` PARTITION (`p_20260302`)", steps[0].sql)
        self.assertIn("DELETE FROM `dw`.`argo_hybrid`", steps[0].fallback_sql)


if __name__ == "__main__":
    unittest.main()
