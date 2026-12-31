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
    parse_inceptor_create_table_ddl,
    parse_inceptor_create_table_list_partitions,
    parse_inceptor_create_table_range_partitions,
    parse_show_partitions_rows,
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
        # ORC_ACID 默认 (auto) 直走 ACID DELETE + INSERT INTO，从源头规避 Error 10221 (AcidOutputFormat 禁止 INSERT OVERWRITE)
        s_auto = adapter.build_day_steps(
            meta_single, meta_single.partition_info.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 2),
            {"inceptor_txn_type": "inceptor"},
        )
        self.assertEqual([s.action_type for s in s_auto], ["SET_SESSION", "DELETE", "INSERT"])
        self.assertIn("SET transaction.type=inceptor", s_auto[0].sql)
        self.assertIn("DELETE FROM `dw`.`orc_part_tbl` WHERE `biz_dt` = '20260302'", s_auto[1].sql)
        self.assertIn("INSERT INTO TABLE `dw`.`orc_part_tbl` PARTITION (`biz_dt`='20260302') SELECT `id`, `amt`", s_auto[2].sql)

        # 显式强制 insert_overwrite 模式仍可产出 INSERT OVERWRITE；若运行期遭遇 Error 10221 则自愈降级并记忆
        s_ow = adapter.build_day_steps(
            meta_single, meta_single.partition_info.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 2),
            {"inceptor_txn_type": "inceptor", "inceptor_write_mode": "insert_overwrite"},
        )
        self.assertEqual([s.action_type for s in s_ow], ["SET_SESSION", "INSERT_OVERWRITE"])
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


class TestInceptorDatePartitionAndVarcharHardening(unittest.TestCase):
    """全面覆盖星环 Inceptor / ArgoDB 日期字段识别、各类分区键（单值/多键/Range/List/子分区）与 VARCHAR 格式探测."""

    def test_parse_describe_formatted_tdh_variants_and_noise_guards(self) -> None:
        # 1) # Single Value Partition Information + Tab 单列行 + "NULL" 字符串哨兵 + # Not a partitioned table 拦截
        rows_sv = [
            ("#col_name\tdata_type\tcomment",),
            ("id\tint\tNULL",),
            ("amt\tdecimal(18,2)\tNone",),
            ("# Single Value Partition Information", "", ""),
            ("# col_name", "data_type", "comment"),
            ("biz_dt", "varchar(10)", "业务日期"),
            ("# Partition Parameters:", "", ""),
            ("numPartitions", "12", ""),
            ("# Detailed Table Information", "", ""),
            ("Type:", "MANAGED_TABLE", ""),
            ("Table Parameters:", "", ""),
            ("", "shiva.table.name", "dw.t_sv"),
        ]
        p_sv = parse_describe_formatted_rows(rows_sv)
        self.assertEqual([c.name for c in p_sv["regular_cols"]], ["id", "amt"])
        self.assertEqual([c.name for c in p_sv["hive_part_cols"]], ["biz_dt"])
        self.assertEqual(p_sv["hive_part_cols"][0].raw_type, "varchar(10)")
        self.assertEqual(p_sv["table_params"].get("shiva.table.name"), "dw.t_sv")

        # 2) # Range Partition Information (Sorted)：含缺类型列、键值标签行、缩进移位行与分区实例噪声行
        rows_rg = [
            ("# Table Columns", "", ""),
            ("id", "bigint", ""),
            ("biz_dt", "varchar(8)", ""),
            ("# Range Partition Information (Sorted)", "", ""),
            ("Range Partition Key:", "biz_dt", ""),
            ("", "org_cd", "varchar(16)"),
            ("p_20260301", "VALUES LESS THAN ('20260302')", ""),
            ("p_20260302", "'20260303'", ""),
            ("# Partition Definition", "", ""),
            ("p_20260303", "varchar(8)", ""),
            ("# Not a partitioned table", "", ""),
            ("fake_col", "string", ""),
        ]
        p_rg = parse_describe_formatted_rows(rows_rg)
        self.assertEqual(p_rg["range_part_cols"], ["biz_dt", "org_cd"])
        self.assertEqual(p_rg["range_part_col_metas"][1].raw_type, "varchar(16)")
        self.assertNotIn("p_20260301", p_rg["range_part_cols"])
        self.assertNotIn("p_20260302", p_rg["range_part_cols"])
        self.assertNotIn("p_20260303", p_rg["range_part_cols"])
        self.assertNotIn("fake_col", [c.name for c in p_rg["regular_cols"]])

        # 3) # List Partition Information + 空类型行 ("sjrq", "", "")
        rows_ls = [
            ("col_name", "data_type", "comment"),
            ("id", "int", ""),
            ("sjrq", "varchar(8)", ""),
            ("# List Partition Information", "", ""),
            ("sjrq", "", ""),
        ]
        p_ls = parse_describe_formatted_rows(rows_ls)
        self.assertEqual(p_ls["list_part_cols"], ["sjrq"])
        self.assertEqual(p_ls["list_part_col_metas"][0].name, "sjrq")

    def test_parse_create_table_ddl_balanced_parens_range_list_single_value_and_subpartition(self) -> None:
        # 1) 带括号类型的 Range 分区键 + TO_DATE / CAST 嵌套括号边界 + MAXVALUE
        ddl_range = """
        CREATE TABLE `dw`.`fact_range` (
          `id` BIGINT,
          `amt` DECIMAL(18, 2),
          `biz_dt` VARCHAR(10) COMMENT '业务日期'
        )
        PARTITIONED BY RANGE (`biz_dt` VARCHAR(10), `org_cd` VARCHAR(16)) (
          PARTITION p_20260301 VALUES LESS THAN (TO_DATE('2026-03-02', 'yyyy-MM-dd')),
          PARTITION p_20260302 VALUES LESS THAN (CAST('20260303' AS VARCHAR(8))),
          PARTITION p_max VALUES LESS THAN (MAXVALUE)
        )
        STORED AS HOLODESK
        """
        rkeys, ritems = parse_inceptor_create_table_range_partitions(ddl_range)
        self.assertEqual(rkeys, ["biz_dt", "org_cd"])
        self.assertEqual(len(ritems), 3)
        self.assertEqual(ritems[0].upper_bound_date, datetime.date(2026, 3, 2))
        self.assertEqual(ritems[1].lower_bound_date, datetime.date(2026, 3, 2))
        self.assertEqual(ritems[1].upper_bound_date, datetime.date(2026, 3, 3))
        self.assertTrue(ritems[2].is_maxvalue)

        # 2) List 分区（同时覆盖 VALUES IN 与 Oracle 风格 VALUES (...) 与 DEFAULT）
        ddl_list = """
        CREATE TABLE `dw`.`fact_list` (
          `id` INT,
          `biz_dt` VARCHAR(8)
        )
        PARTITIONED BY LIST (`biz_dt` VARCHAR(8)) (
          PARTITION p_20260301 VALUES IN ('20260301'),
          PARTITION p_multi VALUES ('20260302', '20260303'),
          PARTITION p_def VALUES IN (DEFAULT)
        )
        STORED AS HOLODESK
        """
        lkeys, litems = parse_inceptor_create_table_list_partitions(ddl_list)
        self.assertEqual(lkeys, ["biz_dt"])
        self.assertEqual(len(litems), 3)
        self.assertEqual(litems[0].list_values, ["'20260301'"])
        self.assertEqual(litems[1].list_values, ["'20260302'", "'20260303'"])
        self.assertTrue(litems[2].is_default)

        # 3) SINGLE VALUE 显式单值分区 & SUBPARTITIONED BY 二级子分区
        ddl_sv = "CREATE TABLE dw.t_sv (id INT) PARTITIONED BY SINGLE VALUE (biz_dt VARCHAR(10)) STORED AS ORC"
        parsed_sv = parse_inceptor_create_table_ddl(ddl_sv)
        self.assertEqual(parsed_sv["partition_kind"], "hive")
        self.assertEqual(parsed_sv["partition_cols"][0].name, "biz_dt")
        self.assertEqual(parsed_sv["partition_cols"][0].raw_type, "VARCHAR(10)")

        ddl_sub = (
            "CREATE TABLE dw.t_sub (id INT, biz_dt VARCHAR(8), org_cd VARCHAR(8)) "
            "PARTITIONED BY RANGE (biz_dt) SUBPARTITIONED BY LIST (org_cd) "
            "(PARTITION p1 VALUES LESS THAN ('20260302')) STORED AS HOLODESK"
        )
        parsed_sub = parse_inceptor_create_table_ddl(ddl_sub)
        self.assertTrue(parsed_sub["has_subpartitions"])
        self.assertEqual(parsed_sub["partition_kind"], "range")

        # 4) SHOW PARTITIONS URL 解码与 __HIVE_DEFAULT_PARTITION__ 过滤
        sp = parse_show_partitions_rows([
            ("biz_dt=2026%2F03%2F01/org_cd=A",),
            ("biz_dt=__HIVE_DEFAULT_PARTITION__/org_cd=B",),
            ("biz_dt=2026%2F03%2F02/org_cd=A",),
        ])
        self.assertEqual(sp["keys"], ["biz_dt", "org_cd"])
        self.assertEqual(sp["values_by_key"]["biz_dt"], ["2026/03/01", "2026/03/02"])

    def test_inspect_table_four_layer_discovery_dedup_and_clean_input(self) -> None:
        adapter = InceptorDialectAdapter(db_type="INCEPTOR", default_schema="dw")

        # 场景 A：DESCRIBE FORMATTED 受限，降级 DESCRIBE 仅返回普通列，靠 SHOW CREATE TABLE 找回 VARCHAR(8) 分区键
        class DescRestrictedSession:
            def query_all(self, sql: str, params=None):
                _ = params
                if sql.startswith("DESCRIBE FORMATTED"):
                    raise RuntimeError("No privilege for DESCRIBE FORMATTED")
                if sql.startswith("DESCRIBE "):
                    return [("id", "int", ""), ("amt", "decimal(18,2)", "")]
                return []

            def probe_all(self, sql: str, params=None):
                _ = params
                if sql.startswith("SHOW CREATE TABLE"):
                    return [("CREATE TABLE dw.t_a (id int, amt decimal(18,2)) PARTITIONED BY (biz_dt varchar(8)) STORED AS ORC",)]
                return []

            def probe_one(self, sql: str, params=None):
                return None

            def probe_scalar(self, sql: str, params=None, default=None):
                return default

        meta_a = adapter.inspect_table(
            DescRestrictedSession(),  # type: ignore[arg-type]
            "dw",
            "t_a",
            " `BIZ_DT`\u00a0",
            datetime.date(2026, 3, 1),
            {},
        )
        self.assertEqual(meta_a.blockers, [])
        self.assertIsNotNone(meta_a.date_column)
        assert meta_a.date_column is not None
        self.assertEqual(meta_a.date_column.name, "biz_dt")
        self.assertEqual(meta_a.date_column.raw_type, "varchar(8)")
        self.assertTrue(meta_a.date_column.is_partition_key)
        self.assertEqual(meta_a.partition_info.strategy, "hive_single")
        self.assertEqual(meta_a.extra["regular_columns"], ["id", "amt"])
        self.assertEqual(meta_a.extra["hive_part_columns"], ["biz_dt"])
        self.assertEqual(meta_a.detected_date_format, DateFormatKind.YYYYMMDD)

        # 场景 B：DESCRIBE FORMATTED 与 SHOW CREATE TABLE 全受限，通过真实 ManagedDbSession + Thrift probe_query_schema
        # (SELECT * WHERE 1=0 返回带表前缀的 t_b.biz_dt VARCHAR(10)) + SHOW PARTITIONS 零扫描还原分区键与 YYYYMMDD 格式
        class FakeThriftCol:
            def __init__(self, column_name: str, data_type: str) -> None:
                self.column_name = column_name
                self.data_type = data_type

        class FakeThriftRestrictedConn:
            def execute_query(self, sql: str, max_rows: int = 500):
                _ = max_rows
                up = sql.strip().upper()
                if up.startswith("DESCRIBE FORMATTED") or up.startswith("SHOW CREATE TABLE"):
                    raise RuntimeError("Permission denied")
                if up.startswith("DESCRIBE "):
                    return [("id", "int", ""), ("amt", "double", "")]
                if up.startswith("SHOW PARTITIONS"):
                    return [("biz_dt=20260301",), ("biz_dt=20260302",)]
                raise RuntimeError("strict mode: unfiltered query forbidden")

            def probe_query_schema(self, sql: str):
                if "SELECT *" in sql.upper() and "1=0" in sql:
                    return [
                        FakeThriftCol("t_b.id", "INT"),
                        FakeThriftCol("t_b.amt", "DOUBLE"),
                        FakeThriftCol("t_b.biz_dt", "VARCHAR(10)"),
                    ]
                raise RuntimeError("unexpected probe")

            def close(self) -> None:
                pass

        sess_b = ManagedDbSession(FakeThriftRestrictedConn(), db_type="INCEPTOR", writable=False)
        meta_b = adapter.inspect_table(sess_b, "dw", "t_b", "biz_dt", datetime.date(2026, 3, 1), {})
        self.assertEqual(meta_b.blockers, [])
        assert meta_b.date_column is not None
        self.assertEqual(meta_b.date_column.name, "biz_dt")
        self.assertEqual(meta_b.date_column.raw_type, "VARCHAR(10)")
        self.assertTrue(meta_b.date_column.is_partition_key)
        self.assertEqual(meta_b.partition_info.strategy, "hive_single")
        self.assertEqual(meta_b.detected_date_format, DateFormatKind.YYYYMMDD)
        self.assertEqual(meta_b.format_detection_source, "show_partitions_source_probe")
        self.assertEqual(meta_b.extra["regular_columns"], ["id", "amt"])

        # 场景 C：Range 分区键同时出现在普通列段与分区段时严格去重（防 INSERT INTO 重复列报错）
        class DupRangeSession:
            def query_all(self, sql: str, params=None):
                _ = params
                if sql.startswith("DESCRIBE FORMATTED"):
                    return [
                        ("# col_name", "data_type", "comment"),
                        ("id", "int", ""),
                        ("biz_dt", "varchar(8)", ""),
                        ("# Range Partition Information", "", ""),
                        ("biz_dt", "varchar(8)", ""),
                        ("# Detailed Table Information", "", ""),
                        ("Table Type:", "MANAGED_TABLE", ""),
                        ("Table Parameters:", "", ""),
                        ("", "stargate.enabled", "true"),
                    ]
                return []

            def probe_all(self, sql: str, params=None):
                if sql.startswith("SHOW CREATE TABLE"):
                    return [
                        (
                            "CREATE TABLE dw.t_dup (id int, biz_dt varchar(8)) "
                            "PARTITIONED BY RANGE (biz_dt) ("
                            "PARTITION p_20260301 VALUES LESS THAN ('20260302'),"
                            "PARTITION p_20260302 VALUES LESS THAN ('20260303')"
                            ") STORED AS HOLODESK",
                        )
                    ]
                return []

            def probe_one(self, sql: str, params=None):
                return None

            def probe_scalar(self, sql: str, params=None, default=None):
                return default

        meta_c = adapter.inspect_table(DupRangeSession(), "dw", "t_dup", "biz_dt", datetime.date(2026, 3, 1), {})  # type: ignore[arg-type]
        self.assertEqual(meta_c.storage_engine, "HOLODESK")
        self.assertEqual([c.name for c in meta_c.columns], ["id", "biz_dt"])
        steps_c = adapter.build_day_steps(meta_c, meta_c.partition_info.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 2), {})
        self.assertEqual(steps_c[1].sql.count("`biz_dt`"), 2)  # 仅在目标列清单与 WHERE 各出现一次

        # 场景 D：真实缺失字段时给出已识别列诊断清单；Layer 4 单列探针可在其他探测均遗漏时精确兜底存在列
        meta_missing = adapter.inspect_table(DupRangeSession(), "dw", "t_dup", "nonexist_dt", datetime.date(2026, 3, 1), {})  # type: ignore[arg-type]
        self.assertTrue(meta_missing.blockers)
        self.assertIn("已识别列: id, biz_dt", meta_missing.blockers[0])

        class Layer4ThriftConn:
            def execute_query(self, sql: str, max_rows: int = 500):
                _ = max_rows
                up = sql.strip().upper()
                if up.startswith("DESCRIBE FORMATTED"):
                    return [
                        ("# col_name", "data_type", "comment"),
                        ("id", "bigint", ""),
                        ("# Detailed Table Information", "", ""),
                        ("Table Type:", "MANAGED_TABLE", ""),
                        ("Table Parameters:", "", ""),
                        ("", "transactional", "true"),
                    ]
                if up.startswith("SHOW CREATE TABLE"):
                    return []
                return []

            def probe_query_schema(self, sql: str):
                if "SELECT *" in sql.upper():
                    return [FakeThriftCol("t_l4.id", "BIGINT")]
                if "`secret_dt`" in sql:
                    return [FakeThriftCol("t_l4.secret_dt", "VARCHAR(8)")]
                raise RuntimeError("SemanticException: Invalid column reference")

            def close(self) -> None:
                pass

        sess_l4 = ManagedDbSession(Layer4ThriftConn(), db_type="INCEPTOR", writable=False)
        meta_l4_hit = adapter.inspect_table(sess_l4, "dw", "t_l4", "secret_dt", datetime.date(2026, 3, 1), {})
        self.assertEqual(meta_l4_hit.blockers, [])
        assert meta_l4_hit.date_column is not None
        self.assertEqual(meta_l4_hit.date_column.name, "secret_dt")
        self.assertEqual(meta_l4_hit.detected_date_format, DateFormatKind.YYYYMMDD)

        meta_l4_miss = adapter.inspect_table(sess_l4, "dw", "t_l4", "truly_missing", datetime.date(2026, 3, 1), {})
        self.assertTrue(meta_l4_miss.blockers)
        self.assertIn("缺失日期字段 [truly_missing]", meta_l4_miss.blockers[0])

    def test_varchar_date_formats_and_length_warning(self) -> None:
        adapter = InceptorDialectAdapter(db_type="INCEPTOR", default_schema="dw")

        # 1) VARCHAR(20) 存时间戳字符串 '2026-03-01 14:25:30'（含首行空串干扰）
        class VarcharTsSession:
            def query_all(self, sql: str, params=None):
                if sql.startswith("DESCRIBE FORMATTED"):
                    return [
                        ("# col_name", "data_type", "comment"),
                        ("id", "int", ""),
                        ("biz_ts", "varchar(20)", ""),
                        ("# Detailed Table Information", "", ""),
                        ("Table Type:", "MANAGED_TABLE", ""),
                        ("Table Parameters:", "", ""),
                        ("", "transactional", "true"),
                    ]
                return []

            def probe_all(self, sql: str, params=None):
                if "TRIM(" in sql:
                    return [("2026-03-01 14:25:30",)]
                if "IS NOT NULL LIMIT 5" in sql:
                    return [("",), ("2026-03-01 14:25:30",)]
                return []

            def probe_one(self, sql: str, params=None):
                if "2026-03-01 00:00:00" in sql:
                    return (1,)
                return None

            def probe_scalar(self, sql: str, params=None, default=None):
                return default

        meta_ts = adapter.inspect_table(VarcharTsSession(), "dw", "t_vts", "biz_ts", datetime.date(2026, 3, 1), {})  # type: ignore[arg-type]
        self.assertEqual(meta_ts.detected_date_format, DateFormatKind.TIMESTAMP_RANGE)
        self.assertTrue(meta_ts.has_non_midnight_time)
        steps_ts = adapter.build_day_steps(meta_ts, meta_ts.partition_info.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 5), {})
        self.assertIn("CONCAT('2026-03-05', SUBSTR(`biz_ts`, 11))", steps_ts[1].sql)
        self.assertNotIn("AS TIMESTAMP", steps_ts[0].sql)

        # 2) VARCHAR(20) 首行为空串且源日无数据，跳过空串抽样识别 YYYYMMDD
        class VarcharEmptyFirstRowSession(VarcharTsSession):
            def probe_one(self, sql: str, params=None):
                return None

            def probe_all(self, sql: str, params=None):
                if "TRIM(" in sql:
                    return [("20260228",)]
                return []

        meta_ef = adapter.inspect_table(VarcharEmptyFirstRowSession(), "dw", "t_vef", "biz_ts", datetime.date(2026, 3, 1), {})  # type: ignore[arg-type]
        self.assertEqual(meta_ef.detected_date_format, DateFormatKind.YYYYMMDD)
        self.assertEqual(meta_ef.format_detection_source, "sample_row_probe")

        # 3) VARCHAR(10) Range 分区表且源日无数据时，从 DDL 边界零扫描推断 YYYYMMDD
        class VarcharRangeBoundSession:
            def query_all(self, sql: str, params=None):
                if sql.startswith("DESCRIBE FORMATTED"):
                    return [
                        ("# col_name", "data_type", "comment"),
                        ("id", "int", ""),
                        ("biz_dt", "varchar(10)", ""),
                        ("# Detailed Table Information", "", ""),
                        ("Table Type:", "MANAGED_TABLE", ""),
                    ]
                return []

            def probe_all(self, sql: str, params=None):
                if sql.startswith("SHOW CREATE TABLE"):
                    return [
                        (
                            "CREATE TABLE dw.t_rb (id int, biz_dt varchar(10)) "
                            "PARTITIONED BY RANGE (biz_dt) ("
                            "PARTITION p_20260228 VALUES LESS THAN ('20260301')"
                            ") STORED AS HOLODESK",
                        )
                    ]
                return []

            def probe_one(self, sql: str, params=None):
                return None

            def probe_scalar(self, sql: str, params=None, default=None):
                return default

        meta_rb = adapter.inspect_table(VarcharRangeBoundSession(), "dw", "t_rb", "biz_dt", datetime.date(2026, 3, 1), {})  # type: ignore[arg-type]
        self.assertEqual(meta_rb.detected_date_format, DateFormatKind.YYYYMMDD)
        self.assertEqual(meta_rb.format_detection_source, "partition_bound_probe")

        # 4) VARCHAR(8) 手动强制 YYYY-MM-DD 时触发声明长度不足告警
        class Varchar8Session(VarcharTsSession):
            def query_all(self, sql: str, params=None):
                if sql.startswith("DESCRIBE FORMATTED"):
                    return [
                        ("# col_name", "data_type", "comment"),
                        ("id", "int", ""),
                        ("biz_dt", "varchar(8)", ""),
                        ("# Detailed Table Information", "", ""),
                        ("Table Type:", "MANAGED_TABLE", ""),
                        ("Table Parameters:", "", ""),
                        ("", "transactional", "true"),
                    ]
                return []

        meta_len = adapter.inspect_table(
            Varchar8Session(),  # type: ignore[arg-type]
            "dw",
            "t_v8",
            "biz_dt",
            datetime.date(2026, 3, 1),
            {"date_format_override": "YYYY-MM-DD"},
        )
        self.assertTrue(any("长度 (8) 小于格式 YYYY-MM-DD 所需长度 (10)" in w for w in meta_len.warnings))

    def test_list_partition_subpartition_and_non_acid_range_steps(self) -> None:
        adapter = InceptorDialectAdapter(db_type="ARGODB", default_schema="dw")

        # 1) Holodesk List 分区：精确单值 TRUNCATE+fallback、缺失日 ADD PARTITION VALUES IN、多值降级 ACID DELETE
        p_list = PartitionInfo(
            is_partitioned=True,
            strategy="list",
            partition_keys=["biz_dt"],
            date_col_is_partition_key=True,
            partitions=[
                PartitionRangeItem(name="p_20260301", upper_bound_raw="'20260301'", list_values=["'20260301'"]),
                PartitionRangeItem(name="p_multi", upper_bound_raw="'20260302', '20260303'", list_values=["'20260302'", "'20260303'"]),
            ],
        )
        meta_list = TableInspectMeta(
            schema_name="dw",
            table_name="fact_list",
            storage_engine="HOLODESK",
            is_transactional=True,
            columns=[
                ColumnMeta(name="id", raw_type="int", ordinal=1),
                ColumnMeta(name="biz_dt", raw_type="varchar(8)", ordinal=2, is_partition_key=True),
            ],
            date_column=ColumnMeta(name="biz_dt", raw_type="varchar(8)", ordinal=2, is_partition_key=True),
            detected_date_format=DateFormatKind.YYYYMMDD,
            partition_info=p_list,
        )
        live = p_list.clone()
        s_trunc = adapter.build_day_steps(meta_list, live, datetime.date(2026, 3, 1), datetime.date(2026, 3, 1), {})
        self.assertEqual(s_trunc[0].action_type, "TRUNCATE_PARTITION")
        self.assertIn("DELETE FROM `dw`.`fact_list`", s_trunc[0].fallback_sql)

        s_multi = adapter.build_day_steps(meta_list, live, datetime.date(2026, 3, 1), datetime.date(2026, 3, 2), {})
        self.assertEqual(s_multi[0].action_type, "DELETE")

        s_add = adapter.build_day_steps(meta_list, live, datetime.date(2026, 3, 1), datetime.date(2026, 3, 5), {})
        self.assertEqual(s_add[0].action_type, "ADD_PARTITION")
        self.assertIn("VALUES IN ('20260305')", s_add[0].sql)

        # 2) 二级子分区 Range 表安全降级 ACID DELETE，不盲目 TRUNCATE/ADD
        p_sub = PartitionInfo(
            is_partitioned=True,
            strategy="range",
            partition_keys=["biz_dt"],
            date_col_is_partition_key=True,
            has_subpartitions=True,
            partitions=[
                PartitionRangeItem(
                    name="p_20260302",
                    upper_bound_raw="'20260303'",
                    lower_bound_date=datetime.date(2026, 3, 2),
                    upper_bound_date=datetime.date(2026, 3, 3),
                )
            ],
        )
        meta_sub = TableInspectMeta(
            schema_name="dw",
            table_name="fact_sub",
            storage_engine="HOLODESK",
            is_transactional=True,
            columns=meta_list.columns,
            date_column=meta_list.date_column,
            detected_date_format=DateFormatKind.YYYYMMDD,
            partition_info=p_sub,
        )
        s_sub = adapter.build_day_steps(meta_sub, p_sub.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 2), {})
        self.assertEqual(s_sub[0].action_type, "DELETE")

        # 3) 非 ACID 单日 Range 表使用位置对齐 INSERT INTO TABLE（不带显式列清单）
        p_na = PartitionInfo(
            is_partitioned=True,
            strategy="range",
            partition_keys=["biz_dt"],
            date_col_is_partition_key=True,
            partitions=[
                PartitionRangeItem(name="p_20260301", upper_bound_raw="'20260302'", lower_bound_date=None, upper_bound_date=datetime.date(2026, 3, 2)),
                PartitionRangeItem(name="p_20260302", upper_bound_raw="'20260303'", lower_bound_date=datetime.date(2026, 3, 2), upper_bound_date=datetime.date(2026, 3, 3)),
            ],
        )
        meta_na = TableInspectMeta(
            schema_name="dw",
            table_name="fact_na_range",
            storage_engine="HIVE_NON_ACID",
            is_transactional=False,
            columns=meta_list.columns,
            date_column=meta_list.date_column,
            detected_date_format=DateFormatKind.YYYYMMDD,
            partition_info=p_na,
        )
        s_na = adapter.build_day_steps(meta_na, p_na.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 2), {})
        self.assertEqual(s_na[0].action_type, "TRUNCATE_PARTITION")
        self.assertTrue(s_na[1].sql.startswith("INSERT INTO TABLE `dw`.`fact_na_range` SELECT "))


class TestInceptorHardeningAndDwsNonRegression(unittest.TestCase):
    """覆盖异常分类、零扫描探针顺序、空分区降级、DDL 同步自愈、锁/事务诊断终止与华为 DWS 零回归."""

    def test_error_classification_helpers(self) -> None:
        import errno
        from backend.db_session import (
            ERROR_CANCELLED,
            ERROR_FATAL,
            ERROR_SQL_COMPAT,
            ERROR_TRANSIENT_CLUSTER,
            ERROR_TRANSPORT_BROKEN,
            classify_db_error,
            is_transient_cluster_error,
            is_transport_broken_error,
        )

        # 1) TRANSPORT_BROKEN
        for exc in (
            TimeoutError("read timed out"),
            BrokenPipeError("broken pipe"),
            ConnectionResetError("connection reset by peer"),
            EOFError("unexpected EOF"),
            OSError(errno.EPIPE, "Broken pipe"),
            RuntimeError("星环 Inceptor HiveServer2 连接已断开"),
            RuntimeError("Thrift 帧序失步 desync"),
        ):
            self.assertTrue(is_transport_broken_error(exc), msg=f"Should be transport broken: {exc!r}")
            self.assertEqual(classify_db_error(exc, "INCEPTOR"), ERROR_TRANSPORT_BROKEN)
        # PG/DWS statement timeout 不应误判为 CANCELLED
        self.assertNotEqual(
            classify_db_error(RuntimeError("canceling statement due to statement timeout"), "DWS"),
            ERROR_CANCELLED,
        )

        # 2) TRANSIENT_CLUSTER
        for exc in (
            RuntimeError("LockException: could not acquire lock on dw.fact_sales"),
            RuntimeError("TransactionAbortedException: txn 42 aborted"),
            RuntimeError("Table dw.fact_sales is currently locked by another transaction"),
            RuntimeError("ZooKeeper lock wait timeout"),
            RuntimeError("Shiva leader busy, please retry"),
            RuntimeError("Holodesk lock conflict on tablet"),
            RuntimeError("MetaStore temporarily unavailable"),
            RuntimeError("ExecutorLostFailure: Executor 2 exited"),
            RuntimeError("Spark Task failed at stage 3"),
            RuntimeError("ServiceUnavailable: HS2 overloaded"),
            RuntimeError("TTransportException: server busy"),
        ):
            self.assertTrue(is_transient_cluster_error(exc, "INCEPTOR"), msg=f"Should be transient: {exc!r}")
            self.assertEqual(classify_db_error(exc, "INCEPTOR"), ERROR_TRANSIENT_CLUSTER)

        # 3) 语法/语义/特性不兼容错误绝不可误判为 TRANSIENT_CLUSTER
        for exc in (
            RuntimeError("ParseException: syntax error near SELECT"),
            RuntimeError("SemanticException: Invalid column reference"),
            RuntimeError("Execution Error: invalid holodesk TBLPROPERTIES in CREATE TABLE"),
            RuntimeError("INSERT OVERWRITE is not supported on Holodesk transactional table"),
            RuntimeError("Code=20014 STARGATE_NONEXIST_STATIC_PARTITION: non-existence partiton"),
        ):
            self.assertFalse(is_transient_cluster_error(exc, "INCEPTOR"), msg=f"Must NOT be transient: {exc!r}")

        # 4) SQL_COMPAT / CANCELLED / FATAL
        self.assertEqual(classify_db_error(RuntimeError("Code=10294 transaction.type"), "INCEPTOR"), ERROR_SQL_COMPAT)
        self.assertEqual(classify_db_error(RuntimeError("Code=10297 transaction.type"), "INCEPTOR"), ERROR_SQL_COMPAT)
        self.assertEqual(classify_db_error(RuntimeError("hive.mapred.mode=strict"), "INCEPTOR"), ERROR_SQL_COMPAT)
        self.assertEqual(classify_db_error(InterruptedError("cancelled"), "INCEPTOR"), ERROR_CANCELLED)
        self.assertEqual(classify_db_error(RuntimeError("ParseException: syntax error"), "INCEPTOR"), ERROR_FATAL)

    def test_probe_date_format_checks_zero_cost_range_list_before_table_scan_and_propagates_transport(self) -> None:
        adapter = InceptorDialectAdapter(db_type="INCEPTOR", default_schema="dw")
        select_calls: list[str] = []

        class ZeroScanSession:
            def query_all(self, sql: str, params=None):
                _ = params
                if sql.startswith("DESCRIBE FORMATTED"):
                    return [
                        ("# col_name", "data_type", "comment"),
                        ("id", "int", ""),
                        ("biz_dt", "varchar(10)", ""),
                        ("# Detailed Table Information", "", ""),
                        ("Table Type:", "MANAGED_TABLE", ""),
                    ]
                return []

            def probe_all(self, sql: str, params=None):
                _ = params
                if sql.startswith("SHOW CREATE TABLE"):
                    return [
                        (
                            "CREATE TABLE dw.t_range (id int, biz_dt varchar(10)) "
                            "PARTITIONED BY RANGE (biz_dt) ("
                            "PARTITION p_20260301 VALUES LESS THAN ('2026-03-02')"
                            ") STORED AS HOLODESK",
                        )
                    ]
                select_calls.append(sql)
                return []

            def probe_one(self, sql: str, params=None):
                _ = params
                select_calls.append(sql)
                return None

            def probe_scalar(self, sql: str, params=None, default=None):
                _ = (sql, params)
                return default

        meta = adapter.inspect_table(ZeroScanSession(), "dw", "t_range", "biz_dt", datetime.date(2026, 3, 1), {})  # type: ignore[arg-type]
        self.assertEqual(meta.detected_date_format, DateFormatKind.YYYY_MM_DD)
        self.assertEqual(meta.format_detection_source, "partition_bound_probe")
        self.assertEqual(select_calls, [], msg="Range DDL 边界已识别格式时绝不应执行任何 SELECT 1 表扫描")

        # 传输超时绝不可被 inspect_table 吞成 blocker
        class BrokenSession:
            is_broken = False

            def query_all(self, sql: str, params=None):
                _ = (sql, params)
                raise TimeoutError("DESCRIBE timed out")

        with self.assertRaises(TimeoutError):
            adapter.inspect_table(BrokenSession(), "dw", "t_range", "biz_dt", datetime.date(2026, 3, 1), {})  # type: ignore[arg-type]

    def test_empty_range_and_list_partitions_degrade_to_delete_and_broadened_recovery(self) -> None:
        adapter = InceptorDialectAdapter(db_type="INCEPTOR", default_schema="dw")
        dcol = ColumnMeta(name="biz_dt", raw_type="varchar(8)", ordinal=2, is_partition_key=True)
        cols = [ColumnMeta(name="id", raw_type="int", ordinal=1), dcol]

        # 空 Range 分区列表 -> 降级 DELETE，绝不盲目 ADD PARTITION
        p_empty_r = PartitionInfo(
            is_partitioned=True,
            strategy="range",
            partition_keys=["biz_dt"],
            date_col_is_partition_key=True,
            partitions=[],
        )
        meta_r = TableInspectMeta(
            schema_name="dw",
            table_name="t_empty_r",
            storage_engine="HOLODESK",
            is_transactional=True,
            columns=cols,
            date_column=dcol,
            detected_date_format=DateFormatKind.YYYYMMDD,
            partition_info=p_empty_r,
        )
        steps_r = adapter.build_day_steps(meta_r, p_empty_r.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 2), {})
        self.assertEqual(steps_r[0].action_type, "DELETE")
        self.assertNotIn("ADD PARTITION", steps_r[0].sql.upper())

        # 空 List 分区列表 -> 降级 DELETE，绝不盲目 ADD PARTITION
        p_empty_l = PartitionInfo(
            is_partitioned=True,
            strategy="list",
            partition_keys=["biz_dt"],
            date_col_is_partition_key=True,
            partitions=[],
        )
        meta_l = TableInspectMeta(
            schema_name="dw",
            table_name="t_empty_l",
            storage_engine="HOLODESK",
            is_transactional=True,
            columns=cols,
            date_column=dcol,
            detected_date_format=DateFormatKind.YYYYMMDD,
            partition_info=p_empty_l,
        )
        steps_l = adapter.build_day_steps(meta_l, p_empty_l.clone(), datetime.date(2026, 3, 1), datetime.date(2026, 3, 2), {})
        self.assertEqual(steps_l[0].action_type, "DELETE")
        self.assertNotIn("ADD PARTITION", steps_l[0].sql.upper())

        # try_recover_step_error: 10294 / 10297 / hive.mapred.mode=strict & 拒绝断连/取消恢复
        step_ins = steps_r[1]
        for code_err in ("Code=10294 transaction required", "Code=10297 txn manager"):
            rec = adapter.try_recover_step_error(
                None, meta_r, step_ins, datetime.date(2026, 3, 1), datetime.date(2026, 3, 2), RuntimeError(code_err), {}  # type: ignore[arg-type]
            )
            self.assertIsNotNone(rec)
            assert rec is not None
            self.assertEqual(rec[0][0].sql, "SET transaction.type=inceptor")

        rec_strict = adapter.try_recover_step_error(
            None,  # type: ignore[arg-type]
            meta_r,
            step_ins,
            datetime.date(2026, 3, 1),
            datetime.date(2026, 3, 2),
            RuntimeError("hive.mapred.mode=strict: queries without partition predicate not allowed"),
            {},
        )
        self.assertIsNotNone(rec_strict)
        assert rec_strict is not None
        self.assertEqual(rec_strict[0][0].sql, "SET hive.mapred.mode=nonstrict")

        self.assertIsNone(
            adapter.try_recover_step_error(
                None, meta_r, step_ins, datetime.date(2026, 3, 1), datetime.date(2026, 3, 2), TimeoutError("timed out"), {}  # type: ignore[arg-type]
            )
        )

    def test_inceptor_ddl_sync_hardening_backup_synthesis_and_restore_recovery(self) -> None:
        adapter = InceptorDialectAdapter(db_type="INCEPTOR", default_schema="dw")

        # 1) _synthesize_create_table_ddl 保留 Range/List 分区与 SORTED BY
        desc_range_sort = [
            ("# col_name", "data_type", "comment"),
            ("id", "bigint", ""),
            ("biz_dt", "varchar(8)", ""),
            ("# Range Partition Information", "", ""),
            ("biz_dt", "varchar(8)", ""),
            ("# Detailed Table Information", "", ""),
            ("Table Type:", "MANAGED_TABLE", ""),
            ("Table Parameters:", "transactional", "true"),
            ("# Storage Information", "", ""),
            ("InputFormat:", "org.apache.hadoop.hive.ql.io.orc.OrcInputFormat", ""),
            ("Bucket Columns:", "[id]", ""),
            ("Num Buckets:", "4", ""),
            ("Sort Columns:", "[Order(col:id, order:1), Order(col:biz_dt, order:0)]", ""),
        ]
        syn_r = adapter._synthesize_create_table_ddl("dw", "t_rs", parse_describe_formatted_rows(desc_range_sort))
        self.assertIn("PARTITIONED BY RANGE (`biz_dt`)", syn_r)
        self.assertIn("CLUSTERED BY (`id`) SORTED BY (`id` ASC, `biz_dt` DESC) INTO 4 BUCKETS", syn_r)

        desc_list = [
            ("# col_name", "data_type", "comment"),
            ("id", "int", ""),
            ("reg", "string", ""),
            ("# List Partition Information", "", ""),
            ("reg", "string", ""),
            ("# Storage Information", "", ""),
            ("Storage Handler:", "io.transwarp.inceptor.storagehandler.HolodeskStorageHandler", ""),
        ]
        syn_l = adapter._synthesize_create_table_ddl("dw", "t_ls", parse_describe_formatted_rows(desc_list))
        self.assertIn("PARTITIONED BY LIST (`reg`)", syn_l)

        # 2) list_backup_tables 返回规范键 + drop_backup_table 准确返回 already_gone + restore 自愈 & COUNT 超时容错
        class _InceptorDdlClient:
            def __init__(self) -> None:
                self.tables = ["fact_a", "fact_a_bak_20260301_120000"]
                self.txn_on = False
                self.crud_on = False
                self.executed: list[str] = []

            def execute_query(self, sql: str, max_rows: int = 0):
                _ = max_rows
                s = sql.strip()
                up = s.upper()
                self.executed.append(s)
                if up == "SHOW DATABASES":
                    return [("dw",)]
                if up.startswith("SHOW TABLES IN "):
                    return [(t,) for t in self.tables]
                if up.startswith("DESCRIBE FORMATTED"):
                    raise RuntimeError("No privilege for DESCRIBE FORMATTED")
                if up.startswith("DESCRIBE "):
                    if "T_RESTORE" in up:
                        return [("id", "bigint", ""), ("biz_dt", "string", "")]
                    if "FACT_A" in up:
                        return [("id", "bigint", ""), ("amt", "decimal(18,2)", "")]
                    return []
                if up.startswith("SHOW CREATE TABLE"):
                    if "T_RESTORE" in up:
                        return [
                            (
                                "CREATE TABLE `dw`.`t_restore` (`id` bigint, `biz_dt` string) "
                                "PARTITIONED BY RANGE (`biz_dt`) (PARTITION p_max VALUES LESS THAN (MAXVALUE)) STORED AS HOLODESK",
                            )
                        ]
                    if "FACT_A" in up:
                        return [("CREATE TABLE `dw`.`fact_a` (`id` bigint, `amt` decimal(18,2)) STORED AS HOLODESK",)]
                    return []
                if up.startswith("SET TRANSACTION.TYPE=INCEPTOR"):
                    self.txn_on = True
                    return []
                if up.startswith("SET HIVE.CRUD.DYNAMIC.PARTITION=TRUE"):
                    self.crud_on = True
                    return []
                if up.startswith("INSERT INTO TABLE "):
                    if not self.txn_on:
                        raise RuntimeError("Code=20132 transaction.type must be inceptor")
                    if not self.crud_on:
                        raise RuntimeError("Code=11340 hive.crud.dynamic.partition must be true")
                    return []
                if up.startswith("SELECT COUNT(1)"):
                    raise TimeoutError("count query timed out after insert")
                if up.startswith("DROP TABLE IF EXISTS"):
                    self.tables = [t for t in self.tables if t != "fact_a_bak_20260301_120000"]
                    return []
                return []

        cli = _InceptorDdlClient()
        sess = ManagedDbSession(cli, db_type="INCEPTOR", writable=True)

        # list_backup_tables 规范键校验
        baks = adapter.list_backup_tables(sess, schema_filter="dw")
        self.assertEqual(len(baks), 1)
        self.assertTrue(baks[0]["exists"])
        self.assertEqual(baks[0]["base_hint"], "fact_a")
        self.assertEqual(baks[0]["origin_table_hint"], "fact_a")
        self.assertEqual(baks[0]["row_count_est"], -1)
        self.assertEqual(baks[0]["row_estimate"], -1)

        # drop_backup_table 存在 -> dropped=True；再次清理 -> already_gone=True
        d1 = adapter.drop_backup_table(sess, "dw", "fact_a_bak_20260301_120000")
        self.assertTrue(d1["dropped"])
        self.assertFalse(d1["already_gone"])
        d2 = adapter.drop_backup_table(sess, "dw", "fact_a_bak_20260301_120000")
        self.assertFalse(d2["dropped"])
        self.assertTrue(d2["already_gone"])

        # extract_table_ddl & inspect_target_table_for_sync 在 DESCRIBE FORMATTED 受限时降级成功
        ext = adapter.extract_table_ddl(sess, "dw", "fact_a")
        self.assertEqual(ext["col_count"], 2)
        insp = adapter.inspect_target_table_for_sync(sess, "dw", "fact_a")
        self.assertTrue(insp["exists"])
        self.assertEqual(len(insp["columns"]), 2)

        # restore_data_from_backup: 20132 + 11340 自愈成功，且后置 COUNT(1) 超时不推翻已提交的回插（返回 -1 + 告警）
        rest = adapter.restore_data_from_backup(sess, "dw", "t_restore", "dw", "t_restore_bak")
        self.assertEqual(rest["restored_rows"], -1)
        self.assertTrue(any("行数复核超时" in w for w in rest["warnings"]))
        self.assertIn("SET transaction.type=inceptor", rest["executed_sqls"])
        self.assertIn("SET hive.crud.dynamic.partition=true", rest["executed_sqls"])

    def test_inceptor_kill_lock_list_blocking_sessions_terminate_and_injection_guards(self) -> None:
        adapter = InceptorDialectAdapter(db_type="INCEPTOR", default_schema="dw")
        self.assertTrue(adapter.capabilities.supports_session_kill)
        self.assertEqual(adapter.capabilities.session_kill_mode, "inceptor_lock_txn")
        # 华为 DWS 零回归
        dws = DwsDialectAdapter(db_type="DWS", default_schema="rdam")
        self.assertTrue(dws.capabilities.supports_session_kill)
        self.assertEqual(dws.capabilities.session_kill_mode, "pg_backend")
        self.assertEqual(dws.capabilities.default_commit_mode, "per_table")
        self.assertTrue(dws.capabilities.supports_savepoint)
        self.assertTrue(dws.capabilities.rowcount_reliable)

        class _InceptorLockClient:
            def __init__(self, zk_mode: bool = False) -> None:
                self.zk_mode = zk_mode
                self.executed: list[str] = []

            def execute_statement(self, sql: str) -> None:
                self.executed.append(sql)

            def execute_query(self, sql: str, max_rows: int = 0):
                _ = max_rows
                self.executed.append(sql)
                up = sql.strip().upper()
                if up.startswith("SHOW LOCKS"):
                    if self.zk_mode:
                        return [("dw@fact_sales\tEXCLUSIVE",), ("dw@other_tbl\tSHARED",)]
                    return [
                        ("Lock ID", "Database", "Table", "Partition", "State", "Type", "Transaction ID", "Last Heartbeat", "Acquired At", "User", "Hostname", "Agent Info"),
                        ("101.1", "dw", "fact_sales", "biz_dt=20260301", "ACQUIRED", "EXCLUSIVE", "8801", "1710000000000", "1710000000000", "etl_u", "10.0.0.5", "INSERT INTO dw.fact_sales"),
                        ("102.1", "dw", "fact_sales", "NULL", "WAITING", "SHARED_READ", "NULL", "NULL", "NULL", "bi_u", "10.0.0.9", ""),
                        ("103.1", "dw", "other_tbl", "NULL", "ACQUIRED", "EXCLUSIVE", "8899", "NULL", "NULL", "other_u", "10.0.0.8", ""),
                    ]
                if up == "SHOW TRANSACTIONS":
                    return [
                        ("Txnid", "State", "Started Time", "Last Heartbeat Time", "User", "Hostname"),
                        ("8801", "OPEN", "1710000000000", "1710000005000", "etl_u", "10.0.0.5"),
                    ]
                if up == "SHOW QUERIES":
                    return [
                        ("Query ID", "User", "Host", "State", "Duration", "Query"),
                        ("q_2026_001", "bi_u", "10.0.0.9", "RUNNING", "35", "SELECT COUNT(*) FROM dw.fact_sales"),
                        ("q_meta_self", "ops", "127.0.0.1", "RUNNING", "1", "SHOW QUERIES"),
                    ]
                if up == "SHOW SESSIONS":
                    raise RuntimeError("ParseException: SHOW SESSIONS not supported in this TDH version")
                return []

        # DbLockManager + SHOW TRANSACTIONS + SHOW QUERIES（且优雅忽略不支持的 SHOW SESSIONS）
        cli = _InceptorLockClient(zk_mode=False)
        sess = ManagedDbSession(cli, db_type="INCEPTOR", writable=True)
        blockers = adapter.list_blocking_sessions(sess, schema_name="dw", table_name="fact_sales")
        by_kind_id = {(b["target_kind"], b["target_id"]): b for b in blockers}
        self.assertIn(("txn", "8801"), by_kind_id)
        self.assertEqual(by_kind_id[("txn", "8801")]["pid"], 8801)
        self.assertTrue(by_kind_id[("txn", "8801")]["can_terminate"])
        self.assertEqual(by_kind_id[("txn", "8801")]["node_name"], "Inceptor-HS2")
        self.assertIn(("lock", "102.1"), by_kind_id)
        self.assertFalse(by_kind_id[("lock", "102.1")]["can_terminate"])
        self.assertIn(("query", "q_2026_001"), by_kind_id)
        self.assertTrue(by_kind_id[("query", "q_2026_001")]["can_terminate"])
        self.assertNotIn(("txn", "8899"), by_kind_id)  # 非目标表已过滤

        # ZooKeeper 旧版输出解析（同时兼容合并 SHOW QUERIES）
        zk_sess = ManagedDbSession(_InceptorLockClient(zk_mode=True), db_type="INCEPTOR", writable=False)
        zk_blockers = adapter.list_blocking_sessions(zk_sess, schema_name="dw", table_name="fact_sales")
        zk_locks = [b for b in zk_blockers if b["target_kind"] == "lock"]
        self.assertEqual(len(zk_locks), 1)
        self.assertFalse(zk_locks[0]["can_terminate"])
        self.assertEqual(zk_locks[0]["lock_mode"], "EXCLUSIVE")

        # terminate_session: txn / query / lock(仅诊断，绝不执行 UNLOCK TABLE) + 注入防护
        r_txn = adapter.terminate_session(sess, 8801, target_id="8801", target_kind="txn")
        self.assertTrue(r_txn["ok"])
        self.assertEqual(r_txn["executed_sql"], "ABORT TRANSACTIONS 8801")

        r_q = adapter.terminate_session(sess, 0, target_id="q_2026_001", target_kind="query")
        self.assertTrue(r_q["ok"])
        self.assertEqual(r_q["executed_sql"], "KILL QUERY 'q_2026_001'")

        r_lk = adapter.terminate_session(sess, 0, target_id="102.1", target_kind="lock")
        self.assertFalse(r_lk["ok"])
        self.assertTrue(r_lk["diagnostic_only"])
        self.assertFalse(any("UNLOCK" in s.upper() for s in cli.executed))

        with self.assertRaises(ValueError):
            adapter.terminate_session(sess, 0, target_id="1; DROP TABLE dw.x", target_kind="txn")
        with self.assertRaises(ValueError):
            adapter.terminate_session(sess, 0, target_id="q1'; DROP TABLE dw.x; --", target_kind="query")

    def test_managed_session_run_probe_preserves_dws_savepoint_and_reraises_transport_broken(self) -> None:
        # DWS 事务内 SQL 报错仍由 SAVEPOINT 安全吸收；但 TimeoutError / InterruptedError 绝不吞掉并标记 is_broken
        events: list[str] = []

        class _FakeDwsCursor:
            description = None
            rowcount = 0

            def execute(self, sql: str, params=None) -> None:
                _ = params
                events.append(sql)
                if "BAD_SQL" in sql:
                    raise RuntimeError("column does not exist")
                if "SLOW_TIMEOUT" in sql:
                    raise TimeoutError("socket timed out")
                if "USER_CANCEL" in sql:
                    raise InterruptedError("cancelled")

            def fetchone(self):
                return (1,)

            def fetchall(self):
                return [(1,)]

            def close(self) -> None:
                pass

        class _FakeDwsRaw:
            autocommit = True

            def cursor(self):
                return _FakeDwsCursor()

            def rollback(self) -> None:
                events.append("ROLLBACK")

            def commit(self) -> None:
                events.append("COMMIT")

        sess = ManagedDbSession(_FakeDwsRaw(), db_type="DWS", writable=True, supports_savepoint=True)
        sess.begin()
        # 1) SQL 语义错误 -> SAVEPOINT 回退并返回 None，会话依然健康
        self.assertIsNone(sess.probe_one("SELECT BAD_SQL"))
        self.assertFalse(sess.is_broken)
        self.assertTrue(any("SAVEPOINT sp_probe_1" in e for e in events))
        self.assertTrue(any("ROLLBACK TO SAVEPOINT sp_probe_1" in e for e in events))

        # 2) InterruptedError -> 立即重抛
        with self.assertRaises(InterruptedError):
            sess.probe_one("SELECT USER_CANCEL")

        # 3) TimeoutError -> 标记 is_broken=True 并立即重抛，绝不吞掉
        with self.assertRaises(TimeoutError):
            sess.probe_one("SELECT SLOW_TIMEOUT")
        self.assertTrue(sess.is_broken)


class TestCopyDateSamplingDialects(unittest.TestCase):
    def test_sampling_option_parsing_estimation_and_labels(self) -> None:
        from backend.dialects.base import (
            build_sampling_summary,
            estimate_sampled_rows,
            format_sampling_label,
            parse_sampling_options,
        )

        self.assertEqual(parse_sampling_options({}), ("all", 0, 100.0))
        self.assertEqual(parse_sampling_options({"sample_mode": "limit", "sample_limit": 500}), ("limit", 500, 100.0))
        self.assertEqual(
            parse_sampling_options({"sample_mode": "percent", "sample_percent": 12.5, "sample_limit": 2000}),
            ("percent", 2000, 12.5),
        )
        self.assertEqual(format_sampling_label({"sample_mode": "all"}), "")
        self.assertEqual(format_sampling_label({"sample_mode": "limit", "sample_limit": 1000}), "限 1,000 行/天")
        self.assertEqual(format_sampling_label({"sample_mode": "percent", "sample_percent": 10}), "抽样 10%")
        self.assertEqual(
            format_sampling_label({"sample_mode": "percent", "sample_percent": 0.5, "sample_limit": 5000}),
            "抽样 0.5% · 封顶 5,000 行/天",
        )
        self.assertEqual(estimate_sampled_rows(10000, {"sample_mode": "limit", "sample_limit": 500}), 500)
        self.assertEqual(estimate_sampled_rows(200, {"sample_mode": "limit", "sample_limit": 500}), 200)
        self.assertEqual(estimate_sampled_rows(10000, {"sample_mode": "percent", "sample_percent": 10}), 1000)
        self.assertEqual(
            estimate_sampled_rows(10000, {"sample_mode": "percent", "sample_percent": 20, "sample_limit": 500}),
            500,
        )
        self.assertEqual(estimate_sampled_rows(-1, {"sample_mode": "limit", "sample_limit": 100}), -1)
        summary = build_sampling_summary({"sample_mode": "percent", "sample_percent": 5})
        self.assertEqual(summary, {"mode": "percent", "limit": 0, "percent": 5.0, "label": "抽样 5%"})

        for bad in (
            {"sample_mode": "bogus"},
            {"sample_mode": "limit", "sample_limit": 0},
            {"sample_mode": "percent", "sample_percent": 0},
            {"sample_mode": "percent", "sample_percent": 120},
        ):
            with self.assertRaises(ValueError, msg=f"Should reject {bad!r}"):
                parse_sampling_options(bad)

    def test_cross_dialect_limit_and_percent_sql_generation(self) -> None:
        from backend.dialects.sqlite import SqliteDialectAdapter

        src_d = datetime.date(2026, 3, 1)
        tgt_d = datetime.date(2026, 3, 2)
        dcol = ColumnMeta(name="biz_dt", raw_type="varchar(8)", ordinal=1)
        cols = [dcol, ColumnMeta(name="acct_id", raw_type="varchar(32)", ordinal=2)]

        # 1. PostgreSQL & Huawei DWS: random() < ratio + LIMIT N（且 DELETE 严禁带抽样或 LIMIT）
        for adapter in (
            PostgresDialectAdapter(db_type="POSTGRESQL", default_schema="public"),
            DwsDialectAdapter(db_type="DWS", default_schema="rdam"),
        ):
            meta = TableInspectMeta(
                schema_name="rdam",
                table_name="fact_bal",
                columns=cols,
                date_column=dcol,
                detected_date_format=DateFormatKind.YYYYMMDD,
                partition_info=PartitionInfo(),
            )
            steps_lim = adapter.build_day_steps(
                meta, PartitionInfo(), src_d, tgt_d, {"sample_mode": "limit", "sample_limit": 1000}
            )
            self.assertNotIn("LIMIT", steps_lim[0].sql)
            self.assertTrue(steps_lim[1].sql.endswith("WHERE \"biz_dt\" = '20260301' LIMIT 1000"))

            steps_pct = adapter.build_day_steps(
                meta,
                PartitionInfo(),
                src_d,
                tgt_d,
                {"sample_mode": "percent", "sample_percent": 0.05, "sample_limit": 5000},
            )
            self.assertNotIn("random()", steps_pct[0].sql)
            self.assertIn("WHERE \"biz_dt\" = '20260301' AND random() < 0.0005 LIMIT 5000", steps_pct[1].sql)

        # 2. 星环 Inceptor / ArgoDB：覆盖单键 OVERWRITE、ACID DML、多键分区、Range 分区及 CRUD 动态分区自愈
        inc = InceptorDialectAdapter(db_type="INCEPTOR", default_schema="dw")
        inc_dcol = ColumnMeta(name="biz_dt", raw_type="varchar(8)", ordinal=2, is_partition_key=True)
        inc_single = TableInspectMeta(
            schema_name="dw",
            table_name="t_part",
            storage_engine="HIVE_NON_ACID",
            is_transactional=False,
            columns=[ColumnMeta("id", "string", 1), inc_dcol],
            date_column=inc_dcol,
            detected_date_format=DateFormatKind.YYYYMMDD,
            partition_info=PartitionInfo(
                is_partitioned=True, strategy="hive_single", partition_keys=["biz_dt"], date_col_is_partition_key=True
            ),
            extra={"regular_columns": ["id"], "hive_part_columns": ["biz_dt"], "date_col_is_first_part_key": True},
        )
        inc_steps = inc.build_day_steps(
            inc_single,
            inc_single.partition_info.clone(),
            src_d,
            tgt_d,
            {"sample_mode": "percent", "sample_percent": 10, "sample_limit": 2000},
        )
        self.assertEqual(inc_steps[-1].action_type, "INSERT_OVERWRITE")
        self.assertIn("WHERE `biz_dt` = '20260301' AND RAND() < 0.1 LIMIT 2000", inc_steps[-1].sql)

        inc_nonpart = TableInspectMeta(
            schema_name="dw",
            table_name="t_holo",
            storage_engine="HOLODESK",
            is_transactional=True,
            columns=[ColumnMeta("id", "string", 1), ColumnMeta("biz_dt", "varchar(8)", 2)],
            date_column=ColumnMeta("biz_dt", "varchar(8)", 2),
            detected_date_format=DateFormatKind.YYYYMMDD,
            partition_info=PartitionInfo(),
        )
        inc_np_steps = inc.build_day_steps(
            inc_nonpart,
            PartitionInfo(),
            src_d,
            tgt_d,
            {"sample_mode": "limit", "sample_limit": 300},
        )
        self.assertNotIn("LIMIT", inc_np_steps[0].sql)
        self.assertTrue(inc_np_steps[1].sql.endswith("WHERE `biz_dt` = '20260301' LIMIT 300"))
        self.assertTrue(inc_np_steps[1].fallback_sql.endswith("WHERE `biz_dt` = '20260301' LIMIT 300"))

        # 验证星环 CRUD 动态分区自愈重放时保留 LIMIT / RAND() 抽样条件
        inc_multi = TableInspectMeta(
            schema_name="dw",
            table_name="t_multi",
            storage_engine="ORC_ACID",
            is_transactional=True,
            columns=[
                ColumnMeta("id", "string", 1),
                inc_dcol,
                ColumnMeta("org_cd", "varchar(8)", 3, is_partition_key=True),
            ],
            date_column=inc_dcol,
            detected_date_format=DateFormatKind.YYYYMMDD,
            partition_info=PartitionInfo(
                is_partitioned=True,
                strategy="hive_multi",
                partition_keys=["biz_dt", "org_cd"],
                date_col_is_partition_key=True,
            ),
            extra={
                "regular_columns": ["id"],
                "hive_part_columns": ["biz_dt", "org_cd"],
                "date_col_is_first_part_key": True,
            },
        )
        m_opts = {"sample_mode": "percent", "sample_percent": 5, "sample_limit": 100}
        m_steps = inc.build_day_steps(inc_multi, inc_multi.partition_info.clone(), src_d, tgt_d, m_opts)
        rec = inc.try_recover_step_error(
            None,  # type: ignore[arg-type]
            inc_multi,
            m_steps[-1],
            src_d,
            tgt_d,
            RuntimeError("hive.crud.dynamic.partition must be enabled"),
            m_opts,
        )
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertIn("AND RAND() < 0.05 LIMIT 100", rec[1])

        # 3. Oracle / 达梦 DM8：使用 ROWNUM <= N 与 DBMS_RANDOM.VALUE < ratio
        ora = OracleStyleDialectAdapter(db_type="DM8", default_schema="APP")
        ora_meta = TableInspectMeta(
            schema_name="APP",
            table_name="FACT_T",
            columns=cols,
            date_column=dcol,
            detected_date_format=DateFormatKind.YYYYMMDD,
            partition_info=PartitionInfo(),
        )
        ora_lim = ora.build_day_steps(
            ora_meta, PartitionInfo(), src_d, tgt_d, {"sample_mode": "limit", "sample_limit": 250}
        )
        self.assertIn("WHERE \"biz_dt\" = '20260301' AND ROWNUM <= 250", ora_lim[1].sql)
        self.assertNotIn("LIMIT", ora_lim[1].sql)
        ora_pct = ora.build_day_steps(
            ora_meta,
            PartitionInfo(),
            src_d,
            tgt_d,
            {"sample_mode": "percent", "sample_percent": 20, "sample_limit": 500},
        )
        self.assertIn("WHERE \"biz_dt\" = '20260301' AND DBMS_RANDOM.VALUE < 0.2 AND ROWNUM <= 500", ora_pct[1].sql)

        # 4. MySQL / Doris / StarRocks：RAND() < ratio + LIMIT N
        my = MysqlStyleDialectAdapter(db_type="MYSQL", default_schema="dw")
        my_meta = TableInspectMeta(
            schema_name="dw",
            table_name="fact_t",
            columns=cols,
            date_column=dcol,
            detected_date_format=DateFormatKind.YYYYMMDD,
            partition_info=PartitionInfo(),
        )
        my_pct = my.build_day_steps(
            my_meta, PartitionInfo(), src_d, tgt_d, {"sample_mode": "percent", "sample_percent": 15}
        )
        self.assertIn("WHERE `biz_dt` = '20260301' AND RAND() < 0.15", my_pct[1].sql)

        # 5. SQLite：无溢出位掩码 RANDOM() + LIMIT N
        sq = SqliteDialectAdapter(db_type="SQLITE", default_schema="main")
        sq_meta = TableInspectMeta(
            schema_name="main",
            table_name="fact_t",
            columns=cols,
            date_column=dcol,
            detected_date_format=DateFormatKind.YYYYMMDD,
            partition_info=PartitionInfo(),
        )
        sq_pct = sq.build_day_steps(
            sq_meta,
            PartitionInfo(),
            src_d,
            tgt_d,
            {"sample_mode": "percent", "sample_percent": 25, "sample_limit": 40},
        )
        self.assertIn("((RANDOM() & 9223372036854775807) % 10000) < 2500 LIMIT 40", sq_pct[1].sql)


if __name__ == "__main__":
    unittest.main()
