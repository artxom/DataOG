"""Data.O.G XML 映射/脚本智能改写、库表元数据漂移比对与「4. 贯标后代码调整」全栈测试.

所有夹具均为脱敏合成数据，严禁引用或依赖仓库根目录外的真实业务样本文件。
"""

from __future__ import annotations

import datetime
import io
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from typing import Any, Dict, List

from app import create_app
from core.platform.context import PlatformContext
from core.platform.license_hub import (
    SCOPE_GLOBAL,
    ed25519_derive_pubkey,
    issue_activation_code_for_seed,
)
from core.platform.models import ColumnMeta, TableMeta
from modules.standard_migrator.sql_rewriter import ChangeRegistry, RewritePatch, apply_patches
from modules.standard_migrator.xml_rewrite_llm import (
    _check_xml_well_formed_safe,
    enhance_xml_rewrite_with_llm,
)
from modules.standard_migrator.xml_rewriter import (
    MetaColumnSpec,
    MetadataIndex,
    TableMetadataSpec,
    XmlRewriteOptions,
    rewrite_xml_deterministic,
)
from tests.test_modules_and_api import TestClient


def _activate_test_ctx(ctx: PlatformContext) -> None:
    seed = b"dataog-xml-rewrite-test-seed-001"
    ctx.license_hub._bind_test_pubkey(ed25519_derive_pubkey(seed))
    code = issue_activation_code_for_seed(
        seed,
        scope=SCOPE_GLOBAL,
        duration_days=90,
        expiry_date=datetime.date.today() + datetime.timedelta(days=89),
    )
    ctx.license_hub.activate(code)


def _synthetic_registry() -> ChangeRegistry:
    return ChangeRegistry.from_effective_mappings(
        [
            {
                "connection_id": "conn-dws",
                "connection_name": "数仓DWS",
                "db_type": "DWS",
                "schema_name": "dwd",
                "table_name": "t_acct_demo",
                "original_col_name": "legacy_cust",
                "current_col_name": "cust_no",
                "historical_names": ["legacy_cust", "mid_cust"],
                "original_col_type": "varchar(16)",
                "current_col_type": "varchar(32)",
                "original_col_comment": "旧客户号",
                "current_col_comment": "标准客户编号 & 代码",
                "name_changed": True,
                "type_changed": True,
                "comment_changed": True,
                "highest_risk_level": "L1",
                "highest_risk_rank": 1,
                "std_code": "STD_CUST_NO",
            },
            {
                "connection_id": "conn-dws",
                "connection_name": "数仓DWS",
                "db_type": "DWS",
                "schema_name": "dwd",
                "table_name": "t_acct_demo",
                "original_col_name": "amt_str",
                "current_col_name": "tx_amt",
                "original_col_type": "varchar(50)",
                "current_col_type": "numeric(18,2)",
                "original_col_comment": "金额串",
                "current_col_comment": "交易金额",
                "name_changed": True,
                "type_changed": True,
                "comment_changed": True,
                "highest_risk_level": "L1",
                "highest_risk_rank": 1,
                "std_code": "STD_TX_AMT",
            },
            {
                "connection_id": "conn-dws",
                "connection_name": "数仓DWS",
                "db_type": "DWS",
                "schema_name": "dwd",
                "table_name": "t_acct_demo",
                "original_col_name": "biz_dt",
                "current_col_name": "biz_dt",
                "original_col_type": "date",
                "current_col_type": "date",
                "name_changed": False,
                "type_changed": False,
                "highest_risk_level": "L4",
                "highest_risk_rank": 4,
            },
            {
                "connection_id": "conn-dws",
                "connection_name": "数仓DWS",
                "db_type": "DWS",
                "schema_name": "dwd",
                "table_name": "t_acct_demo",
                "original_col_name": "cnt_num",
                "current_col_name": "cnt_num",
                "original_col_type": "numeric(10,0)",
                "current_col_type": "numeric(12,0)",
                "name_changed": False,
                "type_changed": True,
                "highest_risk_level": "L3",
                "highest_risk_rank": 3,
            },
            {
                "connection_id": "conn-dws",
                "connection_name": "数仓DWS",
                "db_type": "DWS",
                "schema_name": "dwd",
                "table_name": "t_acct_demo",
                "original_col_name": "orgId",
                "current_col_name": "ORG_NO",
                "original_col_type": "varchar(12)",
                "current_col_type": "varchar(20)",
                "name_changed": True,
                "type_changed": True,
                "highest_risk_level": "L1",
                "highest_risk_rank": 1,
            },
            {
                "connection_id": "conn-dws",
                "connection_name": "数仓DWS",
                "db_type": "DWS",
                "schema_name": "dwd",
                "table_name": "t_acct_demo",
                "original_col_name": "remark_clob",
                "current_col_name": "remark_clob",
                "original_col_type": "text",
                "current_col_type": "clob",
                "name_changed": False,
                "type_changed": False,
                "highest_risk_level": "L4",
                "highest_risk_rank": 4,
            },
        ]
    )


class TestXmlScriptRewriter(unittest.TestCase):
    def test_jbo_deterministic_dual_templates_crlf_swap_conflicts_and_idempotency(self) -> None:
        """验证 JBO 双模板、CRLF 无尾换行保留、原子类型补丁、保守 scale/DATE 策略、列互换、多库冲突、多 Schema 消歧及幂等性."""
        reg = _synthetic_registry()

        # 1. Dual templates (Style A & Style B), Windows CRLF without trailing newline, comments, multi-line tags, Tabs
        jbo_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\r\n'
            '<jbo>\r\n'
            '    <!-- 注释内 legacy_cust 严禁被改动 -->\r\n'
            '    <package name="jbo.demo">\r\n'
            '        <class name="T_ACCT_DEMO" label="合成账户表"\r\n'
            '               keyAttributes="LEGACY_CUST, AMT_STR" briefAttributes="MID_CUST">\r\n'
            '            <manager>\r\n'
            '                <managerProperties>\r\n'
            '                    <property name="table" value="t_acct_demo"/>\r\n'
            '                </managerProperties>\r\n'
            '            </manager>\r\n'
            '            <attributes>\r\n'
            '                <attribute name="LEGACY_CUST" label="旧客户号" type="STRING"\r\n'
            '                           length="16"/>\r\n'
            '                <attribute name="AMT_STR"\tlabel="金额串" type="STRING" length="50"/>\r\n'
            '                <attribute name="BIZ_DT" label="业务日期" type="DATE" length="20"/>\r\n'
            '                <attribute name="CNT_NUM" label="笔数" type="DECIMAL" length="10"/>\r\n'
            '                <attribute name="orgId" label="机构号" type="STRING" length="12" />\r\n'
            '                <attribute name="REMARK_CLOB" label="长说明" type="STRING" length="65535"/>\r\n'
            '            </attributes>\r\n'
            '        </class>\r\n'
            '    </package>\r\n'
            '</jbo>'
        )

        res = rewrite_xml_deterministic(
            jbo_xml,
            reg,
            XmlRewriteOptions(rewrite_types=True, rewrite_comments=True),
        )
        out = res["rewritten_xml"]

        # CRLF and no-trailing-newline strictly preserved; XML comment untouched
        self.assertEqual(res["profile"], "jbo")
        self.assertIn("\r\n", out)
        self.assertFalse(out.endswith("\n"))
        self.assertIn("<!-- 注释内 legacy_cust 严禁被改动 -->", out)

        # Renames + keyAttributes/briefAttributes preserving ', ' separator & never stripping '_' from ORG_NO!
        self.assertIn('keyAttributes="CUST_NO, TX_AMT"', out)
        self.assertIn('briefAttributes="CUST_NO"', out)
        self.assertIn('<attribute name="CUST_NO" label="标准客户编号 &amp; 代码" type="STRING"\r\n                           length="32"/>', out)
        self.assertIn('<attribute name="TX_AMT"\tlabel="交易金额" type="DECIMAL" length="18" scale="2"/>', out)
        self.assertIn('<attribute name="ORG_NO" label="机构号" type="STRING" length="20" />', out)

        # Conservative style rules:
        # - DATE already type="DATE" length="20" stays completely untouched!
        self.assertIn('<attribute name="BIZ_DT" label="业务日期" type="DATE" length="20"/>', out)
        # - DECIMAL(12,0) where original omitted scale stays without scale="0"!
        self.assertIn('<attribute name="CNT_NUM" label="笔数" type="DECIMAL" length="12"/>', out)
        # - CLOB/TEXT preserves existing large length="65535"!
        self.assertIn('<attribute name="REMARK_CLOB" label="长说明" type="STRING" length="65535"/>', out)

        # Atomic XML_TYPE_SPEC_SYNC: unchecking AMT_STR's type patch leaves STRING length="50" cleanly without orphan scale="2"
        type_patch_ids = {p.patch_id for p in res["patches"] if p.kind == "XML_TYPE_SPEC_SYNC"}
        without_types = apply_patches(
            jbo_xml,
            [p for p in res["patches"] if p.patch_id not in type_patch_ids],
        )
        self.assertIn('<attribute name="TX_AMT"\tlabel="交易金额" type="STRING" length="50"/>', without_types)
        self.assertNotIn('scale="2"', without_types)

        # 100% Idempotent on second pass (0 patches)
        res2 = rewrite_xml_deterministic(
            out,
            reg,
            XmlRewriteOptions(rewrite_types=True, rewrite_comments=True),
        )
        self.assertEqual(res2["rewritten_xml"], out)
        self.assertEqual(len(res2["patches"]), 0)

        # 2. Column Swap (col_a <-> col_b with opposite types) + Multi-connection conflict interception
        swap_conflict_reg = ChangeRegistry.from_effective_mappings(
            [
                {
                    "connection_id": "c1",
                    "schema_name": "dwd",
                    "table_name": "t_swap",
                    "original_col_name": "col_a",
                    "current_col_name": "col_b",
                    "original_col_type": "varchar(10)",
                    "current_col_type": "numeric(18,2)",
                    "name_changed": True,
                    "type_changed": True,
                },
                {
                    "connection_id": "c1",
                    "schema_name": "dwd",
                    "table_name": "t_swap",
                    "original_col_name": "col_b",
                    "current_col_name": "col_a",
                    "original_col_type": "numeric(18,2)",
                    "current_col_type": "varchar(32)",
                    "name_changed": True,
                    "type_changed": True,
                },
                {
                    "connection_id": "c1",
                    "schema_name": "dwd",
                    "table_name": "t_swap",
                    "original_col_name": "clash_col",
                    "current_col_name": "target_one",
                    "name_changed": True,
                },
                {
                    "connection_id": "c2",
                    "schema_name": "dwd",
                    "table_name": "t_swap",
                    "original_col_name": "clash_col",
                    "current_col_name": "target_two",
                    "name_changed": True,
                },
            ]
        )
        swap_xml = (
            '<class name="T_SWAP" keyAttributes="COL_A">\n'
            '  <attributes>\n'
            '    <attribute name="COL_A" label="A" type="STRING" length="10"/>\n'
            '    <attribute name="COL_B" label="B" type="DECIMAL" length="18" scale="2"/>\n'
            '    <attribute name="CLASH_COL" label="冲突列" type="STRING" length="10"/>\n'
            '  </attributes>\n'
            '  <manager><managerProperties><property name="table" value="T_SWAP"/></managerProperties></manager>\n'
            '</class>'
        )
        swap_res = rewrite_xml_deterministic(swap_xml, swap_conflict_reg, XmlRewriteOptions())
        self.assertIn('keyAttributes="COL_B"', swap_res["rewritten_xml"])
        self.assertIn('<attribute name="COL_B" label="A" type="DECIMAL" length="18" scale="2"/>', swap_res["rewritten_xml"])
        self.assertIn('<attribute name="COL_A" label="B" type="STRING" length="32"/>', swap_res["rewritten_xml"])
        self.assertIn('<attribute name="CLASH_COL" label="冲突列" type="STRING" length="10"/>', swap_res["rewritten_xml"])
        self.assertTrue(
            any(a.category == "XML_CONFLICTING_RENAME" and a.severity == "ERROR" for a in swap_res["advisories"])
        )

        # 3. Multi-Schema same-table disambiguation (overlap winner vs tie -> XML_AMBIGUOUS_TABLE)
        multi_sch_reg = ChangeRegistry.from_effective_mappings(
            [
                {
                    "schema_name": "dwd",
                    "table_name": "t_multi",
                    "original_col_name": "shared_col",
                    "current_col_name": "dwd_col",
                    "name_changed": True,
                },
                {
                    "schema_name": "dwd",
                    "table_name": "t_multi",
                    "original_col_name": "dwd_only",
                    "current_col_name": "dwd_only_new",
                    "name_changed": True,
                },
                {
                    "schema_name": "ods",
                    "table_name": "t_multi",
                    "original_col_name": "shared_col",
                    "current_col_name": "ods_col",
                    "name_changed": True,
                },
            ]
        )
        disambig_xml = (
            '<class name="T_MULTI" keyAttributes="SHARED_COL">\n'
            '  <attributes>\n'
            '    <attribute name="SHARED_COL" label="S" type="STRING" length="10"/>\n'
            '    <attribute name="DWD_ONLY" label="D" type="STRING" length="10"/>\n'
            '  </attributes>\n'
            '</class>'
        )
        r_win = rewrite_xml_deterministic(disambig_xml, multi_sch_reg, XmlRewriteOptions())
        self.assertIn('name="DWD_COL"', r_win["rewritten_xml"])
        self.assertIn('name="DWD_ONLY_NEW"', r_win["rewritten_xml"])

        tie_xml = (
            '<class name="T_MULTI" keyAttributes="SHARED_COL">\n'
            '  <attributes><attribute name="SHARED_COL" label="S" type="STRING" length="10"/></attributes>\n'
            '</class>'
        )
        r_tie = rewrite_xml_deterministic(tie_xml, multi_sch_reg, XmlRewriteOptions())
        self.assertEqual(len(r_tie["patches"]), 0)
        self.assertTrue(
            any(a.category == "XML_AMBIGUOUS_TABLE" and a.needs_llm for a in r_tie["advisories"])
        )

    def test_jbo_structural_health_audits_duplicates_stale_keys_encoding_and_embedded_sql(self) -> None:
        """验证陈旧主键、大小写合法主键免疫、重复节点同步改写仅提示不删、表达式列、格式瑕疵、GBK 声明告警及 JBO 内嵌 SQL."""
        reg = _synthetic_registry()
        xml_text = (
            '<?xml version="1.0" encoding="GBK"?>\n'
            '<jbo>\n'
            '  <package name="jbo.audit">\n'
            '    <class name="T_ACCT_DEMO" label="副本1" keyAttributes="ORPHAN_KEY" briefAttributes="">\n'
            '      <manager>\n'
            '        <managerProperties>\n'
            '          <property name="table" value="t_acct_demo"/>\n'
            '          <property name="query" value="SELECT O.legacy_cust FROM O WHERE O.amt_str &lt; \'100\'"/>\n'
            '          <property name="where"><![CDATA[O.legacy_cust = \'A\' AND O.amt_str < \'50\']]></property>\n'
            '        </managerProperties>\n'
            '      </manager>\n'
            '      <attributes>\n'
            '        <attribute name="LEGACY_CUST" label="客户" type="STRING" length="16"/>\n'
            '        <attribute name="LEGACY_CUST" label="重复客户" type="STRING" length="16"/>\n'
            '        <attribute name="count(LEGACY_CUST)" label="计数" type="INT" length=""/>\n'
            '        <attribute name="EXTRA_FLAG" label="标志" type="String" length="20 "/>\n'
            '        <attribute name="SEQ_ID" label="序号" type="LONG" length="190"/>\n'
            '      </attributes>\n'
            '    </class>\n'
            '    <class name="T_ACCT_DEMO" label="副本2" keyAttributes="ORGID">\n'
            '      <attributes>\n'
            '        <attribute name="orgId" label="机构" type="STRING" length="12"/>\n'
            '        <attribute name="LEGACY_CUST" label="客户2" type="STRING" length="16"/>\n'
            '      </attributes>\n'
            '      <manager><managerProperties><property name="table" value="t_acct_demo"/></managerProperties></manager>\n'
            '    </class>\n'
            '    <class name="T_CASE_PK_OK" label="仅大小写差异主键合法" keyAttributes="ITEMID">\n'
            '      <attributes>\n'
            '        <attribute name="itemId" label="条目ID" type="STRING" length="32"/>\n'
            '      </attributes>\n'
            '    </class>\n'
            '  </package>\n'
            '</jbo>'
        )

        res = rewrite_xml_deterministic(
            xml_text,
            reg,
            XmlRewriteOptions(fix_encoding_declaration=True),
        )
        out = res["rewritten_xml"]
        cats = {a.category for a in res["advisories"]}

        # Encoding mismatch warned & fixed when fix_encoding_declaration=True
        self.assertIn("XML_ENCODING_MISMATCH", cats)
        self.assertIn('encoding="UTF-8"', out)

        # Duplicate <class> and duplicate <attribute>: BOTH copies rewritten, ZERO deleted, WARN emitted
        self.assertIn("XML_DUPLICATE_CLASS", cats)
        self.assertIn("XML_DUPLICATE_ATTR", cats)
        self.assertEqual(out.count('<class name="T_ACCT_DEMO"'), 2)
        self.assertEqual(out.count('<attribute name="CUST_NO"'), 3)

        # Stale orphan keyAttributes caught for ORPHAN_KEY, ZERO false positive for T_CASE_PK_OK (ITEMID vs itemId)
        stale_advs = [a for a in res["advisories"] if a.category == "XML_STALE_KEY_ATTR"]
        self.assertEqual(len(stale_advs), 1)
        self.assertEqual(stale_advs[0].column_name, "ORPHAN_KEY")
        self.assertTrue(stale_advs[0].needs_llm)

        # Expression attr, format anomalies, and Java ref notice all emitted
        self.assertIn("XML_EXPR_ATTR_NAME", cats)
        self.assertIn("XML_ATTR_FORMAT_ANOMALY", cats)
        self.assertIn("XML_JAVA_REF_NOTICE", cats)
        self.assertEqual(res["health_summary"]["format_anomaly_count"], 3)

        # JBO embedded SQL in attribute (entity-escaped) AND CDATA (raw '<' preserved!)
        self.assertIn("SELECT O.cust_no FROM O WHERE O.tx_amt &lt; 100", out)
        self.assertIn("<![CDATA[O.cust_no = 'A' AND O.tx_amt < 50]]>", out)

    def test_workspace_metadata_drift_sync_for_offline_dba_migrations(self) -> None:
        """验证可选「库表元数据漂移比对」开关：零变更日志下自动发现并同步 DBA 线下改表产生的类型/长度/主键漂移与失踪列."""
        empty_reg = ChangeRegistry([])
        meta_index = MetadataIndex(
            [
                TableMetadataSpec(
                    schema_name="dwd",
                    table_name="t_offline_dba",
                    columns={
                        "cust_no": MetaColumnSpec("CUST_NO", "varchar(64)", "varchar(64)", "客户标准编号", True, 1),
                        "bal_amt": MetaColumnSpec("BAL_AMT", "numeric(18,2)", "numeric(18,2)", "余额", False, 2),
                        "biz_dt": MetaColumnSpec("BIZ_DT", "date", "date", "日期", False, 3),
                    },
                    primary_keys=["CUST_NO"],
                ),
                TableMetadataSpec(
                    schema_name="dwd",
                    table_name="t_pk_diff",
                    columns={
                        "id_a": MetaColumnSpec("ID_A", "varchar(32)", "varchar(32)", "", True, 1),
                        "id_b": MetaColumnSpec("ID_B", "varchar(32)", "varchar(32)", "", False, 2),
                    },
                    primary_keys=["ID_A"],
                ),
            ]
        )

        xml_text = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<jbo>\n'
            '  <package name="jbo.offline">\n'
            '    <class name="T_OFFLINE_DBA" label="线下已贯标表" keyAttributes="OLD_SERIALNO">\n'
            '      <manager><managerProperties><property name="table" value="t_offline_dba"/></managerProperties></manager>\n'
            '      <attributes>\n'
            '        <attribute name="CUST_NO" label="旧标签" type="STRING" length="10"/>\n'
            '        <attribute name="BAL_AMT" label="余额" type="STRING" length="20"/>\n'
            '        <attribute name="BIZ_DT" label="日期" type="DATE" length="20"/>\n'
            '        <attribute name="GHOST_COL" label="线下已改名列" type="STRING" length="8"/>\n'
            '      </attributes>\n'
            '    </class>\n'
            '    <class name="T_PK_DIFF" label="主键不一致表" keyAttributes="ID_B">\n'
            '      <attributes>\n'
            '        <attribute name="ID_A" label="A" type="STRING" length="32"/>\n'
            '        <attribute name="ID_B" label="B" type="STRING" length="32"/>\n'
            '      </attributes>\n'
            '    </class>\n'
            '  </package>\n'
            '</jbo>'
        )

        # Off by default -> zero drift patches
        res_off = rewrite_xml_deterministic(
            xml_text, empty_reg, XmlRewriteOptions(sync_with_metadata=False), metadata_index=meta_index
        )
        self.assertEqual(len(res_off["patches"]), 0)

        # On -> syncs type/length drift, repairs stale orphan keyAttributes deterministically, flags missing col & non-stale PK drift
        res_on = rewrite_xml_deterministic(
            xml_text,
            empty_reg,
            XmlRewriteOptions(sync_with_metadata=True, rewrite_comments=True),
            metadata_index=meta_index,
        )
        out = res_on["rewritten_xml"]
        self.assertIn('keyAttributes="CUST_NO"', out)
        self.assertIn('<attribute name="CUST_NO" label="客户标准编号" type="STRING" length="64"/>', out)
        self.assertIn('<attribute name="BAL_AMT" label="余额" type="DECIMAL" length="18" scale="2"/>', out)
        # Conservative DATE length="20" preserved!
        self.assertIn('<attribute name="BIZ_DT" label="日期" type="DATE" length="20"/>', out)
        # Non-stale PK drift creates MEDIUM patch (unselected by default) + WARN advisory
        self.assertIn('keyAttributes="ID_B"', out)
        self.assertTrue(
            any(p.kind == "XML_META_PK_SYNC" and p.confidence == "MEDIUM" and not p.selected for p in res_on["patches"])
        )
        self.assertTrue(
            any(a.category == "XML_META_COL_MISSING" and a.column_name == "GHOST_COL" and a.needs_llm for a in res_on["advisories"])
        )

    def test_mybatis_mapper_and_generic_xml_bridge_and_cdata_projection(self) -> None:
        """验证 MyBatis Mapper XML（外部 DOCTYPE、resultMap、CDATA、<where>/<if>/#{}、<include refid>）与 Hibernate/通用 XML."""
        reg = _synthetic_registry()

        mybatis_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE mapper PUBLIC "-//mybatis.org//DTD Mapper 3.0//EN" "http://mybatis.org/dtd/mybatis-3-mapper.dtd">\n'
            '<mapper namespace="com.demo.AcctMapper">\n'
            '  <resultMap id="AcctMap" type="com.demo.AcctEntity">\n'
            '    <id column="LEGACY_CUST" property="custNo" jdbcType="VARCHAR"/>\n'
            '    <result column="AMT_STR" property="txAmt" jdbcType="VARCHAR"/>\n'
            '    <result column="BIZ_DT" property="bizDt"/>\n'
            '  </resultMap>\n'
            '  <sql id="Base_Column_List">\n'
            '    legacy_cust, amt_str, biz_dt\n'
            '  </sql>\n'
            '  <select id="findAccts" resultMap="AcctMap">\n'
            '    SELECT <include refid="Base_Column_List"/>\n'
            '    FROM dwd.t_acct_demo a\n'
            '    <where>\n'
            '      <if test="legacyCust != null">\n'
            '        AND a.legacy_cust = #{legacyCust}\n'
            '        AND a.amt_str &lt; \'100\'\n'
            '      </if>\n'
            '      <![CDATA[ AND a.amt_str > \'10\' ]]>\n'
            '    </where>\n'
            '  </select>\n'
            '  <select id="dynQuery">\n'
            '    SELECT legacy_cust FROM ${tableName}\n'
            '  </select>\n'
            '</mapper>'
        )

        res = rewrite_xml_deterministic(mybatis_xml, reg, XmlRewriteOptions())
        out = res["rewritten_xml"]
        self.assertEqual(res["profile"], "mybatis")
        # External DOCTYPE preserved verbatim
        self.assertIn('<!DOCTYPE mapper PUBLIC "-//mybatis.org//DTD Mapper 3.0//EN"', out)
        # resultMap column & jdbcType updated; <result> without jdbcType untouched
        self.assertIn('<id column="CUST_NO" property="custNo" jdbcType="VARCHAR"/>', out)
        self.assertIn('<result column="TX_AMT" property="txAmt" jdbcType="DECIMAL"/>', out)
        self.assertIn('<result column="BIZ_DT" property="bizDt"/>', out)
        # <sql id="Base_Column_List"> rewritten via <include> host table scope!
        self.assertIn("cust_no, tx_amt, biz_dt", out)
        # <where>/<if>/#{} preserved; OGNL test & #{legacyCust} untouched; entity &lt; and CDATA '>' handled properly
        self.assertIn('<if test="legacyCust != null">', out)
        self.assertIn("AND a.cust_no = #{legacyCust}", out)
        self.assertIn("AND a.tx_amt &lt; 100", out)
        self.assertIn("<![CDATA[ AND a.tx_amt > 10 ]]>", out)
        # Dynamic ${tableName} flagged for LLM review
        self.assertTrue(any(a.category == "XML_MYBATIS_DYNAMIC_SQL" and a.needs_llm for a in res["advisories"]))

        # Hibernate .hbm.xml deterministic support
        hbm_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<hibernate-mapping>\n'
            '  <class name="Acct" table="t_acct_demo" schema="dwd">\n'
            '    <id name="custNo" column="legacy_cust" type="string"/>\n'
            '    <property name="txAmt" column="amt_str" type="string"/>\n'
            '  </class>\n'
            '</hibernate-mapping>'
        )
        hbm_res = rewrite_xml_deterministic(hbm_xml, reg, XmlRewriteOptions())
        self.assertIn('column="cust_no"', hbm_res["rewritten_xml"])
        self.assertIn('column="tx_amt"', hbm_res["rewritten_xml"])

        # Generic custom XML subtree定位 (skips XML comments)
        generic_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<reportConfig>\n'
            '  <!-- legacy_cust in comment must be ignored -->\n'
            '  <dataset id="ds1" sourceTable="t_acct_demo">\n'
            '    <field bind="legacy_cust" title="客户"/>\n'
            '  </dataset>\n'
            '</reportConfig>'
        )
        gen_res = rewrite_xml_deterministic(generic_xml, reg, XmlRewriteOptions())
        self.assertEqual(gen_res["profile"], "generic_xml")
        cand_advs = [a for a in gen_res["advisories"] if a.category == "XML_GENERIC_REWRITE_CANDIDATE"]
        self.assertEqual(len(cand_advs), 1)
        self.assertTrue(cand_advs[0].needs_llm)

        # MyBatis <update><set><if> trailing comma + Phase-2 TRIM(a.amt_str) -> CAST + = '' -> IS NULL
        mb_upd = (
            '<mapper namespace="demo.upd">\n'
            '  <update id="updAcct">\n'
            '    UPDATE dwd.t_acct_demo\n'
            '    <set>\n'
            '      <if test="txAmt != null">amt_str = #{txAmt},</if>\n'
            '      <if test="custNo != null">legacy_cust = #{custNo},</if>\n'
            '    </set>\n'
            '    WHERE legacy_cust = #{oldCust}\n'
            '  </update>\n'
            '  <select id="qTrim">\n'
            '    SELECT a.legacy_cust, TRIM(a.amt_str) AS t_amt\n'
            '    FROM dwd.t_acct_demo a WHERE a.amt_str = \'\'\n'
            '  </select>\n'
            '</mapper>'
        )
        upd_res = rewrite_xml_deterministic(mb_upd, reg, XmlRewriteOptions())
        self.assertIn("tx_amt = #{txAmt},", upd_res["rewritten_xml"])
        self.assertIn("cust_no = #{custNo},", upd_res["rewritten_xml"])
        self.assertIn("WHERE cust_no = #{oldCust}", upd_res["rewritten_xml"])
        self.assertIn("TRIM(CAST(a.tx_amt AS VARCHAR)) AS t_amt", upd_res["rewritten_xml"])
        self.assertIn("WHERE a.tx_amt IS NULL", upd_res["rewritten_xml"])

        # Malformed/truncated XML must not crash or hang scanner
        malformed = '<jbo><package name="p"><class name="T_ACCT_DEMO"><attributes><attribute name="LEGACY_CUST" type="STRING'
        mal_res = rewrite_xml_deterministic(malformed, reg, XmlRewriteOptions())
        self.assertEqual(mal_res["profile"], "jbo")

    def test_stage2_llm_class_batching_and_six_anti_hallucination_safe_xml_gates(self) -> None:
        """验证 0-Token 短路、<class> 级分批摘要、逐条增量 6 道门禁（含 XXE/外部 DOCTYPE/幻觉 keyAttributes/删节点拦截）与优雅降级."""
        reg = _synthetic_registry()
        meta_idx = MetadataIndex(
            [
                TableMetadataSpec(
                    schema_name="dwd",
                    table_name="t_acct_demo",
                    columns={
                        "cust_no": MetaColumnSpec("CUST_NO", "varchar(32)", "varchar(32)", "", True, 1),
                        "tx_amt": MetaColumnSpec("TX_AMT", "numeric(18,2)", "numeric(18,2)", "", False, 2),
                    },
                    primary_keys=["CUST_NO"],
                )
            ]
        )

        class _FakeLLMHub:
            def __init__(self, responses: List[Dict[str, Any]], should_fail: bool = False) -> None:
                self.calls: List[Dict[str, Any]] = []
                self.responses = list(responses)
                self.should_fail = should_fail

            def resolve_provider_and_model(self, provider_id="", model="", require_ready=True):
                return (
                    type("Prof", (), {"provider_id": provider_id or "deepseek"})(),
                    model or "DeepSeek-v4-flash",
                )

            def chat_completion(self, **kwargs):
                self.calls.append(kwargs)
                if self.should_fail:
                    raise RuntimeError("simulated timeout")
                payload = self.responses.pop(0) if self.responses else {"patches": [], "notes": []}
                return {
                    "content": json.dumps(payload, ensure_ascii=False),
                    "usage": {"prompt_tokens": 120, "completion_tokens": 45, "total_tokens": 165},
                }

        # 1. Clean XML -> 0-Token short-circuit
        clean_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<jbo><package name="p">\n'
            '  <class name="T_ACCT_DEMO" keyAttributes="LEGACY_CUST">\n'
            '    <attributes><attribute name="LEGACY_CUST" label="客户" type="STRING" length="16"/></attributes>\n'
            '  </class>\n'
            '</package></jbo>'
        )
        det_clean = rewrite_xml_deterministic(clean_xml, reg, XmlRewriteOptions())
        hub_zero = _FakeLLMHub([])
        hyb_zero = enhance_xml_rewrite_with_llm(
            original_xml=clean_xml, det_result=det_clean, registry=reg, llm_hub=hub_zero
        )
        self.assertFalse(hyb_zero["llm_meta"]["used"])
        self.assertEqual(len(hub_zero.calls), 0)

        # 2. Mixed valid + 6 malicious/hallucinated LLM patches -> ONLY valid patch accepted, bad patches rejected individually!
        hotspot_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\r\n'
            '<jbo>\r\n'
            '  <package name="jbo.hot">\r\n'
            '    <class name="T_ACCT_DEMO" label="热点表" keyAttributes="STALE_OLD_KEY">\r\n'
            '      <manager><managerProperties><property name="table" value="t_acct_demo"/></managerProperties></manager>\r\n'
            '      <attributes>\r\n'
            '        <attribute name="LEGACY_CUST" label="客户" type="STRING" length="16"/>\r\n'
            '        <attribute name="count(LEGACY_CUST)" label="数量" type="INT" length="10"/>\r\n'
            '      </attributes>\r\n'
            '    </class>\r\n'
            '  </package>\r\n'
            '</jbo>'
        )
        det_hot = rewrite_xml_deterministic(hotspot_xml, reg, XmlRewriteOptions(), metadata_index=meta_idx)
        mixed_llm_resp = {
            "patches": [
                # VALID: fixes stale keyAttributes to real post-Stage1 attribute CUST_NO
                {
                    "line": 4,
                    "original_snippet": 'keyAttributes="STALE_OLD_KEY"',
                    "rewritten_snippet": 'keyAttributes="CUST_NO"',
                    "category": "STALE_KEY_REPAIR",
                    "confidence": "HIGH",
                    "reason": "依据库表主键修正陈旧主键",
                    "mapping_ref": "dwd.t_acct_demo.cust_no",
                },
                # GATE 4 (Broken XML): unclosed attribute quote
                {
                    "line": 8,
                    "original_snippet": 'name="count(LEGACY_CUST)"',
                    "rewritten_snippet": 'name="count(CUST_NO)',
                    "category": "EXPR_OR_EMBEDDED_SQL",
                    "confidence": "HIGH",
                    "reason": "broken quote",
                },
                # GATE 4/6 (XXE injection): <!ENTITY payload
                {
                    "line": 8,
                    "original_snippet": 'name="count(LEGACY_CUST)"',
                    "rewritten_snippet": 'name="count(CUST_NO)"/><!DOCTYPE x [<!ENTITY a "b">]><x a="1"',
                    "category": "EXPR_OR_EMBEDDED_SQL",
                    "confidence": "HIGH",
                    "reason": "xxe attempt",
                },
                # GATE 5a (Anti-reversion): tries to revert Stage 1 CUST_NO back to LEGACY_CUST
                {
                    "line": 7,
                    "original_snippet": 'name="CUST_NO"',
                    "rewritten_snippet": 'name="LEGACY_CUST"',
                    "category": "FUZZY_COL_RENAME",
                    "confidence": "HIGH",
                    "reason": "revert attempt",
                },
                # GATE 5b (Hallucinated column): invents FAKE_HALLUCINATED_COL
                {
                    "line": 8,
                    "original_snippet": 'name="count(LEGACY_CUST)"',
                    "rewritten_snippet": 'name="count(FAKE_HALLUCINATED_COL)"',
                    "category": "EXPR_OR_EMBEDDED_SQL",
                    "confidence": "HIGH",
                    "reason": "hallucinated col",
                },
                # GATE 5c (Hallucinated keyAttributes not in <class> attributes!)
                {
                    "line": 4,
                    "original_snippet": 'label="热点表"',
                    "rewritten_snippet": 'label="热点表" keyAttributes="TX_AMT"',
                    "category": "STALE_KEY_REPAIR",
                    "confidence": "HIGH",
                    "reason": "TX_AMT not in this class attributes",
                },
                # GATE 6 (Structural node deletion): tries to strip </class>
                {
                    "line": 10,
                    "original_snippet": "    </class>",
                    "rewritten_snippet": "    <!-- removed -->",
                    "category": "GENERIC_XML_REWRITE",
                    "confidence": "HIGH",
                    "reason": "delete class attempt",
                },
                # VALID #2: fixes expression column count(LEGACY_CUST) -> count(CUST_NO)
                {
                    "line": 8,
                    "original_snippet": 'name="count(LEGACY_CUST)"',
                    "rewritten_snippet": 'name="count(CUST_NO)"',
                    "category": "EXPR_OR_EMBEDDED_SQL",
                    "confidence": "HIGH",
                    "reason": "同步表达式内改名列",
                    "mapping_ref": "dwd.t_acct_demo.cust_no",
                },
            ],
            "notes": ["已复核热点类"],
        }
        hub_mixed = _FakeLLMHub([mixed_llm_resp])
        hyb_mixed = enhance_xml_rewrite_with_llm(
            original_xml=hotspot_xml,
            det_result=det_hot,
            registry=reg,
            llm_hub=hub_mixed,
            metadata_index=meta_idx,
        )
        self.assertTrue(hyb_mixed["llm_meta"]["used"])
        self.assertEqual(hyb_mixed["llm_meta"]["accepted_patches"], 2)
        self.assertEqual(hyb_mixed["llm_meta"]["rejected_patches"], 6)
        self.assertIn('keyAttributes="CUST_NO"', hyb_mixed["rewritten_xml"])
        self.assertIn('name="count(CUST_NO)"', hyb_mixed["rewritten_xml"])
        self.assertIn("\r\n", hyb_mixed["rewritten_xml"])

        # 3. Multi-batch slicing (>5 hotspot classes split into 2 batches) + LLM failure graceful degradation
        many_classes = ['<?xml version="1.0" encoding="UTF-8"?>', '<jbo><package name="jbo.batch">']
        for i in range(7):
            many_classes.append(f'  <class name="T_BATCH_{i}" keyAttributes="ORPHAN_{i}">')
            many_classes.append(f'    <attributes><attribute name="COL_{i}" label="L" type="STRING" length="10"/></attributes>')
            many_classes.append("  </class>")
        many_classes.append("</package></jbo>")
        batch_xml = "\n".join(many_classes)
        det_batch = rewrite_xml_deterministic(batch_xml, ChangeRegistry([]), XmlRewriteOptions())
        hub_batch = _FakeLLMHub([{"patches": [], "notes": ["b1"]}, {"patches": [], "notes": ["b2"]}])
        hyb_batch = enhance_xml_rewrite_with_llm(
            original_xml=batch_xml, det_result=det_batch, registry=reg, llm_hub=hub_batch
        )
        self.assertEqual(hyb_batch["llm_meta"]["batches_sent"], 2)
        self.assertEqual(len(hub_batch.calls), 2)

        hub_fail = _FakeLLMHub([], should_fail=True)
        hyb_fail = enhance_xml_rewrite_with_llm(
            original_xml=hotspot_xml, det_result=det_hot, registry=reg, llm_hub=hub_fail
        )
        self.assertFalse(hyb_fail["llm_meta"]["used"])
        self.assertIn("simulated timeout", hyb_fail["llm_meta"]["error"])
        self.assertEqual(hyb_fail["rewritten_xml"], det_hot["rewritten_xml"])

    def test_end_to_end_xml_rewrite_api_upload_metadata_sync_and_zip_export(self) -> None:
        """端到端 API 测试：/sql-rewrite/context 元数据表计数、/xml-rewrite/analyze、/upload (GBK) 及 /export-zip."""
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(private_root=tmp)
            ctx: PlatformContext = app.state.platform_ctx
            _activate_test_ctx(ctx)
            try:
                # Seed cached table metadata (for offline DBA metadata drift sync!)
                ctx.store.save_table_meta(
                    "conn-test",
                    TableMeta(
                        schema_name="dwd",
                        table_name="t_api_xml",
                        exists=True,
                        primary_keys=["CUST_NO"],
                        columns=[
                            ColumnMeta(
                                column_name="CUST_NO",
                                data_type="varchar(64)",
                                normalized_type="varchar(64)",
                                column_comment="客户号",
                                is_primary_key=True,
                                ordinal_position=1,
                            ),
                            ColumnMeta(
                                column_name="BAL_AMT",
                                data_type="numeric(18,2)",
                                normalized_type="numeric(18,2)",
                                column_comment="余额",
                                is_primary_key=False,
                                ordinal_position=2,
                            ),
                        ],
                    ),
                )

                client = TestClient(app)

                # 1. Context endpoint exposes metadata_cached_tables
                ctx_resp = client.get("/api/modules/standard_migrator/sql-rewrite/context")
                self.assertEqual(ctx_resp.status_code, 200)
                self.assertGreaterEqual(ctx_resp.json()["summary"]["metadata_cached_tables"], 1)

                # Empty XML input returns 400 cleanly
                empty_resp = client.post(
                    "/api/modules/standard_migrator/xml-rewrite/analyze",
                    json={"xml_text": "   "},
                )
                self.assertEqual(empty_resp.status_code, 400)

                # 2. POST /xml-rewrite/analyze with external JSON + sync_with_metadata=True
                ext_json = json.dumps(
                    {
                        "effective_column_mappings": [
                            {
                                "schema_name": "dwd",
                                "table_name": "t_api_xml",
                                "original_col_name": "old_cust",
                                "current_col_name": "cust_no",
                                "original_col_type": "varchar(16)",
                                "current_col_type": "varchar(64)",
                                "name_changed": True,
                                "type_changed": True,
                                "highest_risk_level": "L1",
                            }
                        ]
                    }
                )
                sample_xml = (
                    '<?xml version="1.0" encoding="UTF-8"?>\n'
                    '<jbo><package name="jbo.api">\n'
                    '  <class name="T_API_XML" keyAttributes="OLD_CUST">\n'
                    '    <attributes>\n'
                    '      <attribute name="OLD_CUST" label="旧客户" type="STRING" length="16"/>\n'
                    '      <attribute name="BAL_AMT" label="余额" type="STRING" length="20"/>\n'
                    '    </attributes>\n'
                    '  </class>\n'
                    '</package></jbo>'
                )
                ana = client.post(
                    "/api/modules/standard_migrator/xml-rewrite/analyze",
                    json={
                        "xml_text": sample_xml,
                        "filename": "api_demo.xml",
                        "external_changelog_json": ext_json,
                        "sync_with_metadata": True,
                    },
                )
                self.assertEqual(ana.status_code, 200)
                body = ana.json()
                self.assertTrue(body["ok"])
                f0 = body["files"][0]
                self.assertIn('keyAttributes="CUST_NO"', f0["rewritten_xml"])
                self.assertIn('<attribute name="CUST_NO" label="旧客户" type="STRING" length="64"/>', f0["rewritten_xml"])
                self.assertIn('<attribute name="BAL_AMT" label="余额" type="DECIMAL" length="18" scale="2"/>', f0["rewritten_xml"])
                self.assertTrue(f0["health_summary"]["well_formed"])
                self.assertEqual(f0["health_summary"]["well_formed_error"], "")

                # 2b. Verify health_summary.well_formed for multi-root fragment (incl. BOM), malformed XML, plain SQL, inter-element garbage, and DTD bypass
                for good_name, good_payload in [
                    (
                        "multi_frag.xml",
                        '<class name="A"><attributes><attribute name="X" type="STRING"/></attributes></class>\n<class name="B"><attributes><attribute name="Y" type="STRING"/></attributes></class>',
                    ),
                    (
                        "bom_multi_frag.xml",
                        '\ufeff<class name="A"/><class name="B"/>',
                    ),
                ]:
                    frag_resp = client.post(
                        "/api/modules/standard_migrator/xml-rewrite/analyze",
                        json={"xml_text": good_payload, "filename": good_name},
                    )
                    self.assertEqual(frag_resp.status_code, 200, good_name)
                    self.assertTrue(frag_resp.json()["files"][0]["health_summary"]["well_formed"], good_name)

                for bad_name, bad_payload in [
                    ("truncated.xml", '<jbo><package name="p"><class name="T"><attributes><attribute name="A" type="STRING'),
                    ("plain_sql.xml", "SELECT * FROM dwd.t_api_xml"),
                    ("trailing_junk.xml", '<?xml version="1.0" encoding="UTF-8"?><jbo/> TRAILING_JUNK'),
                    ("inter_elem_garbage.xml", '<class name="A"/> GARBAGE_TEXT <class name="B"/>'),
                    ("bom_xml_decl_multi_root.xml", '\ufeff<?xml version="1.0" encoding="UTF-8"?><a/><b/>'),
                    ("dtd_quoted_gt_bypass.xml", '<!DOCTYPE root SYSTEM "a>b" [ <!ELEMENT root ANY> ]><root/>'),
                ]:
                    bad_resp = client.post(
                        "/api/modules/standard_migrator/xml-rewrite/analyze",
                        json={"xml_text": bad_payload, "filename": bad_name},
                    )
                    self.assertEqual(bad_resp.status_code, 200, bad_name)
                    hs_bad = bad_resp.json()["files"][0]["health_summary"]
                    self.assertFalse(hs_bad["well_formed"], f"{bad_name} should NOT be well_formed")
                    self.assertTrue(bool(hs_bad.get("well_formed_error")), f"{bad_name} should report well_formed_error")

                # 3. POST /xml-rewrite/upload with GBK bytes & fix_encoding_declaration=true
                gbk_xml_str = (
                    '<?xml version="1.0" encoding="GBK"?>\n'
                    '<class name="T_API_XML" keyAttributes="OLD_CUST">\n'
                    '  <attributes><attribute name="OLD_CUST" label="客户编号" type="STRING" length="16"/></attributes>\n'
                    '</class>'
                )
                up = client.post(
                    "/api/modules/standard_migrator/xml-rewrite/upload",
                    files={
                        "files": ("gbk_demo.xml", gbk_xml_str.encode("gb18030"), "application/xml"),
                        "changelog_file": ("base.json", ext_json.encode("utf-8"), "application/json"),
                    },
                    data={"fix_encoding_declaration": "true"},
                )
                self.assertEqual(up.status_code, 200)
                uf0 = up.json()["files"][0]
                self.assertIn('encoding="UTF-8"', uf0["rewritten_xml"])
                self.assertIn('label="客户编号"', uf0["rewritten_xml"])
                self.assertIn('name="CUST_NO"', uf0["rewritten_xml"])
                self.assertTrue(uf0["health_summary"]["well_formed"])

                # 4. POST /xml-rewrite/export-zip
                zp = client.post(
                    "/api/modules/standard_migrator/xml-rewrite/export-zip",
                    json={
                        "files": [
                            {
                                "filename": "api_demo.xml",
                                "rewritten_xml": f0["rewritten_xml"],
                                "unified_diff": f0["unified_diff"],
                                "profile": f0["profile"],
                                "changed": True,
                                "applied_patch_count": f0["stats"]["selected_patches"],
                                "advisory_count": f0["stats"]["advisory_count"],
                            }
                        ]
                    },
                )
                self.assertEqual(zp.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(zp.content), "r") as zf:
                    names = set(zf.namelist())
                    self.assertIn("rewritten/api_demo.xml", names)
                    self.assertIn("diffs/api_demo.xml.diff", names)
                    self.assertIn("XML_REWRITE_REPORT.md", names)
                    self.assertIn("XML_REWRITE_AUDIT.json", names)
                    self.assertIn('name="CUST_NO"', zf.read("rewritten/api_demo.xml").decode("utf-8"))
            finally:
                ctx.close()

    def test_frontend_code_adjust_step4_xml_panel_large_diff_and_css_guards(self) -> None:
        """验证 Step 4 全栈前端零 XSS、语法合规、CSS 防裁切守卫、大文件 Myers Diff 性能与 Node.js 运行时闭环."""
        root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        js_files = [
            os.path.join(root_dir, "static", "js", "apps", "index.js"),
            os.path.join(root_dir, "static", "js", "ui", "sql_code_box.js"),
            os.path.join(root_dir, "static", "js", "api", "migrator_api.js"),
            os.path.join(root_dir, "static", "js", "views", "code_adjust", "rewrite_utils.js"),
            os.path.join(root_dir, "static", "js", "views", "code_adjust", "xml_rewrite_panel.js"),
            os.path.join(root_dir, "static", "js", "views", "code_adjust_view.js"),
            os.path.join(root_dir, "static", "js", "views", "standard_view.js"),
            os.path.join(root_dir, "static", "js", "views", "standard_migrator_view.js"),
            os.path.join(root_dir, "static", "js", "views", "standard_migrator", "sql_rewrite_panel.js"),
        ]
        node_bin = shutil.which("node")
        for jf in js_files:
            with open(jf, "r", encoding="utf-8") as fh:
                src = fh.read()
            self.assertNotIn("innerHTML", src, f"{jf} 禁止使用 innerHTML")
            self.assertNotIn("outerHTML", src, f"{jf} 禁止使用 outerHTML")
            self.assertNotIn("insertAdjacentHTML", src, f"{jf} 禁止使用 insertAdjacentHTML")
            self.assertNotRegex(src, r"\bwindow\.(?:alert|confirm|prompt)\s*\(")
            if jf.endswith("xml_rewrite_panel.js"):
                self.assertNotIn("`<attribute", src, "checkbox 标签不应包含原始 Markdown 反引号")
                self.assertNotIn("`<class>`", src, "checkbox 标签不应包含原始 Markdown 反引号")
            if node_bin:
                proc = subprocess.run([node_bin, "--check", jf], capture_output=True, text=True, check=False)
                self.assertEqual(proc.returncode, 0, f"{jf} 语法错误: {proc.stderr}")

        # Verify CSS non-symmetric 4-tab layout guard while preserving existing assertions
        css_path = os.path.join(root_dir, "static", "css", "workbench.css")
        with open(css_path, "r", encoding="utf-8") as fh:
            css_text = fh.read()
        self.assertIn('[data-window-app="standard"] .win-titlebar', css_text)
        self.assertIn("minmax(130px, auto) auto minmax(200px, 1fr)", css_text)

        if not node_bin:
            return

        node_script = r"""
import path from "node:path";
import { pathToFileURL } from "node:url";

class MockNode {
  constructor(tag) {
    this.tagName = String(tag || "div").toUpperCase();
    this.children = [];
    this.attributes = new Map();
    this.listeners = new Map();
    this.style = {};
    this.dataset = {};
    this.className = "";
    this.value = "";
    this.textContent = "";
    this.hidden = false;
    this.checked = false;
    const self = this;
    this.classList = {
      add(...cs) { self.className = [...new Set([...(self.className||"").split(/\s+/).filter(Boolean), ...cs])].join(" "); },
      remove(...cs) { const s = new Set(cs); self.className = (self.className||"").split(/\s+/).filter(x => x && !s.has(x)).join(" "); },
      toggle(c, f) { const has = (self.className||"").split(/\s+/).includes(c); const on = f === undefined ? !has : Boolean(f); if (on) this.add(c); else this.remove(c); },
      contains(c) { return (self.className||"").split(/\s+/).includes(c); },
    };
  }
  appendChild(c) { this.children.push(c); return c; }
  replaceChildren(...ns) { this.children = ns.filter(Boolean); }
  setAttribute(k, v) { this.attributes.set(k, String(v)); }
  getAttribute(k) { return this.attributes.get(k) ?? null; }
  addEventListener(e, fn) { (this.listeners.get(e) || this.listeners.set(e, []).get(e)).push(fn); }
  removeEventListener() {}
  querySelector() { return null; }
  querySelectorAll() { return []; }
  closest() { return null; }
  remove() {}
}

globalThis.Node = MockNode;
globalThis.localStorage = { getItem: () => null, setItem() {} };
globalThis.window = { addEventListener() {}, removeEventListener() {}, dispatchEvent() {}, innerWidth: 1280, innerHeight: 800 };
globalThis.document = {
  head: new MockNode("head"),
  body: new MockNode("body"),
  createElement: (tag) => new MockNode(tag),
  createElementNS: (_ns, tag) => new MockNode(tag),
  createTextNode: (t) => Object.assign(new MockNode("#text"), { textContent: String(t) }),
  getElementById: () => null,
  querySelector: () => null,
  addEventListener() {},
  removeEventListener() {},
};

const root = process.argv[1];
const imp = (rel) => import(pathToFileURL(path.join(root, rel)).href);

const { computeLineDiffRows, applySelectedPatchesClient, applySelectedPatchesDetailed } = await imp("static/js/views/code_adjust/rewrite_utils.js");
const { CodeAdjustView } = await imp("static/js/views/code_adjust_view.js");
const { StandardView } = await imp("static/js/views/standard_view.js");
const { SqlCodeBox } = await imp("static/js/ui/sql_code_box.js");
const { migratorApi } = await imp("static/js/api/migrator_api.js");
await imp("static/js/apps/index.js");
const { getDesktopApp, resolveAppRoute } = await imp("static/js/core/app_registry.js");

// 0. Verify apps/index.js standard summary & legacyRoutes for Step 3 (v5.0 decoupled comparator)
const stdApp = getDesktopApp("standard");
if (!stdApp || stdApp.defaultSummary !== "字典 · 落标 · 调码") {
  throw new Error(`Unexpected standard defaultSummary: ${stdApp?.defaultSummary}`);
}
const rAdj = resolveAppRoute("code_adjust");
const rSql = resolveAppRoute("sql_rewrite");
const rXml = resolveAppRoute("xml_rewrite");
if (
  rAdj?.appId !== "standard" || rAdj?.context?.mode !== "code_adjust" ||
  rSql?.appId !== "standard" || rSql?.context?.mode !== "code_adjust" || rSql?.context?.tab !== "sql" ||
  rXml?.appId !== "standard" || rXml?.context?.mode !== "code_adjust" || rXml?.context?.tab !== "xml"
) {
  throw new Error(`Unexpected legacyRoutes resolution: ${JSON.stringify({ rAdj, rSql, rXml })}`);
}

// 1. Large-file Myers Diff verification (900 lines with edits at BOTH L10 and L885 -> n*m = 810,900 >> 250,000!)
const bigA = [];
for (let i = 1; i <= 900; i++) bigA.push(`  <attribute name="COL_${i}" label="字段${i}" type="STRING" length="32"/>`);
const bigB = [...bigA];
bigB.splice(9, 0, '  <attribute name="ADDED_COL" label="新增" type="INT" length="10"/>');
bigB[885] = '  <attribute name="COL_885_NEW" label="字段885" type="DECIMAL" length="18" scale="2"/>';
const bigDiff = computeLineDiffRows(bigA.join("\n"), bigB.join("\n"), 2);
if (bigDiff.changedLines !== 3) {
  throw new Error(`Expected exact 3 changed lines on 900-line XML diff (1 insert + 1 del/add), got ${bigDiff.changedLines}`);
}

// 2. SqlCodeBox XML parameterization
const xmlBox = new SqlCodeBox({ filename: "jbo_out.xml", value: "<jbo/>", readOnly: true });
if (xmlBox.downloadLabel !== ".xml" || !xmlBox.mimeType.includes("application/xml")) {
  throw new Error(`SqlCodeBox XML config mismatch: label=${xmlBox.downloadLabel}, mime=${xmlBox.mimeType}`);
}

// 3. StandardView 3-step tabs & lazy _codeAdjustPane & Step 2 -> Step 3 shortcut
const sv = new StandardView();
if (sv._codeAdjustPane !== null) {
  throw new Error("StandardView must lazily instantiate _codeAdjustPane");
}
const hdr = sv.getHeaderParts();
const tabTexts = hdr.center.children.map((b) => b.textContent);
if (tabTexts.length !== 3 || tabTexts[2] !== "3. 贯标后代码调整") {
  throw new Error(`Unexpected StandardView tabs: ${JSON.stringify(tabTexts)}`);
}

// Verify Step 2 StandardMigratorView stripped sql_rewrite subMode (3 tabs only)
const mv = sv.migratorPane;
mv.render();
const step2Tabs = mv.tablistMount.children[0].children[0].children.map((b) => b.textContent);
if (step2Tabs.length !== 3 || step2Tabs.some((t) => t.includes("SQL 脚本改写"))) {
  throw new Error(`Step 2 should only have 3 tabs without sql_rewrite, got: ${JSON.stringify(step2Tabs)}`);
}

// 4. CodeAdjustView shared subbar across SQL & XML tabs + XmlRewritePanel live patch toggle
const cv = new CodeAdjustView();
cv.connectionFilter = "conn-1";
cv.mode = "hybrid";
cv.externalJsonText = JSON.stringify({
  effective_column_mappings: [
    { schema_name: "dwd", table_name: "t_x", original_col_name: "a", current_col_name: "b", name_changed: true }
  ]
});
cv.activeTab = "xml";
cv.render();
if (cv.xmlPanel._getShared().connectionFilter !== "conn-1" || cv.xmlPanel._getShared().mode !== "hybrid") {
  throw new Error("CodeAdjustView failed to share subbar config with XmlRewritePanel");
}
const xp = cv.xmlPanel;
xp.syncWithMetadata = true;
const origXml = '<attribute name="OLD_C" type="STRING" length="10"/>';
const xmlPatches = [
  { patch_id: "xp_1", phase: 1, line: 1, col: 18, start: 17, end: 22, original_text: "OLD_C", replacement_text: "NEW_C", selected: true },
  { patch_id: "xp_2", phase: 1, line: 1, col: 25, start: 24, end: 49, original_text: 'type="STRING" length="10"', replacement_text: 'type="DECIMAL" length="18" scale="2"', selected: true },
];
const fullXml = applySelectedPatchesClient(origXml, xmlPatches, new Set(["xp_1", "xp_2"]));
if (fullXml !== '<attribute name="NEW_C" type="DECIMAL" length="18" scale="2"/>') {
  throw new Error(`XmlRewritePanel patch synthesis mismatch: ${fullXml}`);
}
const noTypeXml = applySelectedPatchesClient(origXml, xmlPatches, new Set(["xp_1"]));
if (noTypeXml !== '<attribute name="NEW_C" type="STRING" length="10"/>') {
  throw new Error(`Atomic type uncheck mismatch: ${noTypeXml}`);
}

// 5. Zero-width Phase-1 patch ordering independence (matches Python apply_patches)
const zwSrc = '<class name="T" keyAttributes="">';
const zwP1 = { patch_id: "z", start: 31, end: 31, line: 1, col: 32, original_text: "", replacement_text: "CUST_NO", phase: 1, source: "DETERMINISTIC" };
const zwP2 = { patch_id: "a", start: 31, end: 32, line: 1, col: 32, original_text: '"', replacement_text: '" ', phase: 1, source: "DETERMINISTIC" };
const zwA = applySelectedPatchesDetailed(zwSrc, [zwP1, zwP2], new Set(["z", "a"]));
const zwB = applySelectedPatchesDetailed(zwSrc, [zwP2, zwP1], new Set(["z", "a"]));
if (zwA.text !== zwB.text || zwA.text !== '<class name="T" keyAttributes="CUST_NO" >') {
  throw new Error(`Zero-width order dependence detected: ${zwA.text} vs ${zwB.text}`);
}

// 6. Sample JBO XML generator properly escapes &, <, >, " in column comments
cv.externalJsonText = JSON.stringify({
  effective_column_mappings: [
    { schema_name: "dwd", table_name: "t_x", original_col_name: "old_c", current_col_name: "new_c", original_col_comment: '客户 & <等级> "A"', name_changed: true }
  ]
});
xp._loadSampleJboXmlFromMappings();
if (!xp.scripts[0].content.includes('label="客户 &amp; &lt;等级&gt; &quot;A&quot;"')) {
  throw new Error(`Sample JBO XML failed to escape XML entities: ${xp.scripts[0].content}`);
}

// 7. CodeAdjustView.loadContext handles concurrent filter switches without dropping latest request
const pendingCtx = [];
migratorApi.getSqlRewriteContext = ({ connectionId }) => new Promise((resolve) => {
  pendingCtx.push({ connectionId, resolve });
});
const req1 = cv.loadContext({ silent: true });
cv.connectionFilter = "conn-latest";
const req2 = cv.loadContext({ silent: true });
if (pendingCtx.length !== 2 || pendingCtx[1].connectionId !== "conn-latest") {
  throw new Error(`Expected 2 concurrent loadContext requests, got ${pendingCtx.length}`);
}
pendingCtx[1].resolve({ summary: { table_count: 42 }, connections: [], checkpoints: [], llm_models: [], effective_mappings: [] });
await req2;
pendingCtx[0].resolve({ summary: { table_count: 1 }, connections: [], checkpoints: [], llm_models: [], effective_mappings: [] });
await req1;
if (cv.context?.summary?.table_count !== 42) {
  throw new Error(`Stale loadContext response overwrote newer state: ${JSON.stringify(cv.context)}`);
}

// 8. StandardView.mount accepts both context.tab and context.subMode for code_adjust
migratorApi.getSqlRewriteContext = async () => ({ summary: { table_count: 0 }, connections: [], checkpoints: [], llm_models: [], effective_mappings: [] });
const mountHost = new MockNode("div");
await sv.mount(mountHost, { mode: "code_adjust", tab: "xml" });
if (sv.mode !== "code_adjust" || sv.codeAdjustPane.activeTab !== "xml") {
  throw new Error(`StandardView.mount(tab=xml) failed: mode=${sv.mode}, tab=${sv.codeAdjustPane.activeTab}`);
}
await sv.mount(mountHost, { mode: "code_adjust", subMode: "sql" });
if (sv.codeAdjustPane.activeTab !== "sql") {
  throw new Error(`StandardView.mount(subMode=sql) failed: tab=${sv.codeAdjustPane.activeTab}`);
}
await sv.mount(mountHost, { mode: "code_adjust", subMode: "xml" });
if (sv.codeAdjustPane.activeTab !== "xml") {
  throw new Error(`StandardView.mount(subMode=xml) failed: tab=${sv.codeAdjustPane.activeTab}`);
}
await sv.mount(mountHost, { mode: "code_adjust", subMode: "sql_rewrite" });
if (sv.codeAdjustPane.activeTab !== "sql") {
  throw new Error(`StandardView.mount(subMode=sql_rewrite) failed: tab=${sv.codeAdjustPane.activeTab}`);
}

// 9. XmlRewritePanel summaryBar renders well-formedness badge from health_summary.well_formed
const collectTextAndBadges = (node, out = []) => {
  if (!node) return out;
  if (String(node.className || "").includes("badge")) {
    out.push({ text: node.textContent, className: node.className, title: node.title || "" });
  }
  for (const ch of node.children || []) collectTextAndBadges(ch, out);
  return out;
};
xp.scripts = [{ id: "wf_1", filename: "wf.xml", content: "<jbo/>" }];
xp.activeScriptId = "wf_1";
xp.result = {
  files: [{
    filename: "wf.xml",
    original_filename: "wf.xml",
    profile: "jbo",
    original_xml: "<jbo/>",
    rewritten_xml: "<jbo/>",
    patches: [],
    advisories: [],
    llm_meta: {},
    health_summary: { well_formed: true, well_formed_error: "" },
  }],
};
const okBadges = collectTextAndBadges(xp._renderRightResultPane());
if (!okBadges.some((b) => b.text === "XML 良构 ✓" && b.className.includes("badge-success"))) {
  throw new Error(`Expected XML 良构 ✓ success badge, got: ${JSON.stringify(okBadges)}`);
}
xp.result.files[0].health_summary = { well_formed: false, well_formed_error: "unclosed token: line 1" };
const badBadges = collectTextAndBadges(xp._renderRightResultPane());
const badWf = badBadges.find((b) => b.text === "XML 语法异常" && b.className.includes("badge-danger"));
if (!badWf || !badWf.title.includes("unclosed token")) {
  throw new Error(`Expected XML 语法异常 danger badge with error title, got: ${JSON.stringify(badBadges)}`);
}

// 10. Live DOMParser re-validation when user toggles checkboxes in browser (deviating from backend rewritten_xml)
const prevDOMParser = globalThis.DOMParser;
globalThis.DOMParser = class MockDOMParser {
  parseFromString(str) {
    const s = String(str || "");
    const isBroken = s.includes("<broken") && !s.includes("</broken>");
    const isFrag = s.startsWith("<__dataog_frag__>");
    if (isBroken) {
      return {
        getElementsByTagName: (t) => (t === "parsererror" ? [{ textContent: "Opening and ending tag mismatch" }] : []),
      };
    }
    if (!isFrag && s.includes("<class") && s.indexOf("<class") !== s.lastIndexOf("<class")) {
      return {
        getElementsByTagName: (t) => (t === "parsererror" ? [{ textContent: "Extra content at the end of the document" }] : []),
      };
    }
    if (isFrag) {
      const inner = s.slice("<__dataog_frag__>".length, -"</__dataog_frag__>".length);
      const hasGarbage = inner.includes("GARBAGE");
      return {
        getElementsByTagName: () => [],
        documentElement: {
          childNodes: hasGarbage
            ? [{ nodeType: 1 }, { nodeType: 3, nodeValue: "GARBAGE" }, { nodeType: 1 }]
            : [{ nodeType: 1 }, { nodeType: 3, nodeValue: "\n" }, { nodeType: 1 }],
        },
      };
    }
    return { getElementsByTagName: () => [] };
  }
};
try {
  xp.result.files[0] = {
    filename: "wf.xml",
    original_filename: "wf.xml",
    profile: "jbo",
    original_xml: "<broken>",
    rewritten_xml: "<broken></broken>",
    patches: [{ patch_id: "p1", phase: 1, start: 8, end: 8, line: 1, original_text: "", replacement_text: "</broken>", selected: true, source: "DETERMINISTIC", confidence: "HIGH" }],
    advisories: [],
    llm_meta: {},
    health_summary: { well_formed: true, well_formed_error: "" },
  };
  // Uncheck p1 -> liveXml becomes "<broken>" (!== rewritten_xml) -> DOMParser flags XML 语法异常!
  xp.selectedPatchesByFile.set("wf.xml", new Set());
  const toggledBad = collectTextAndBadges(xp._renderRightResultPane());
  if (!toggledBad.some((b) => b.text === "XML 语法异常" && b.className.includes("badge-danger"))) {
    throw new Error(`Expected live DOMParser XML 语法异常 after unchecking fix patch, got: ${JSON.stringify(toggledBad)}`);
  }
  // Check inter-element stray text & internal DTD rejection in live evaluator
  const strayRes = xp._evaluateLiveWellFormed('<class a="1"/> GARBAGE <class b="2"/>', xp.result.files[0]);
  if (strayRes.ok !== false) throw new Error("Expected live DOMParser evaluator to reject stray inter-element text");
  const dtdRes = xp._evaluateLiveWellFormed('<!DOCTYPE x SYSTEM "a>b" [ <!ELEMENT x ANY> ]><x/>', xp.result.files[0]);
  if (dtdRes.ok !== false) throw new Error("Expected live DOMParser evaluator to reject internal DTD subset");
  const cleanFragRes = xp._evaluateLiveWellFormed('<class a="1"/>\n<class b="2"/>', xp.result.files[0]);
  if (cleanFragRes.ok !== true) throw new Error("Expected live DOMParser evaluator to accept clean multi-element fragment");
} finally {
  if (prevDOMParser === undefined) delete globalThis.DOMParser;
  else globalThis.DOMParser = prevDOMParser;
}

sv.destroy();
cv.destroy();
console.log("XML_CODE_ADJUST_FRONTEND_OK");
"""
        proc = subprocess.run(
            [node_bin, "--input-type=module", "-e", node_script, root_dir],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"Node 前端 Step 4 & XML 改写面板验证失败:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn("XML_CODE_ADJUST_FRONTEND_OK", proc.stdout)

    def test_adversarial_xml_phase2_projection_mybatis_fragments_llm_gates_and_multi_conn_metadata(self) -> None:
        """深度对抗回归：长改名偏移 Phase-2 精确投影、CDATA 边界降级、MyBatis 别名片段/constructor、GBK expat、Gate 5c/6 绕过拦截及多连接元数据冲突."""
        reg = ChangeRegistry.from_effective_mappings(
            [
                {
                    "schema_name": "dwd",
                    "table_name": "t_acct_demo",
                    "original_col_name": "legacy_cust",
                    "current_col_name": "cust_no",
                    "original_col_type": "varchar(16)",
                    "current_col_type": "varchar(32)",
                    "name_changed": True,
                    "type_changed": True,
                    "highest_risk_level": "L1",
                },
                {
                    "schema_name": "dwd",
                    "table_name": "t_acct_demo",
                    "original_col_name": "amt_str",
                    "current_col_name": "tx_amt",
                    "original_col_type": "varchar(50)",
                    "current_col_type": "numeric(18,2)",
                    "name_changed": True,
                    "type_changed": True,
                    "highest_risk_level": "L1",
                },
                {
                    "schema_name": "dwd",
                    "table_name": "t_acct_demo",
                    "original_col_name": "a",
                    "current_col_name": "very_long_standard_column_name_cust_identifier",
                    "original_col_type": "varchar(10)",
                    "current_col_type": "varchar(64)",
                    "name_changed": True,
                    "type_changed": True,
                    "highest_risk_level": "L1",
                },
                {
                    "schema_name": "dwd",
                    "table_name": "t_acct_demo",
                    "original_col_name": "org_id",
                    "current_col_name": "org_no",
                    "original_col_type": "varchar(10)",
                    "current_col_type": "varchar(20)",
                    "name_changed": True,
                    "type_changed": True,
                    "highest_risk_level": "L1",
                },
            ]
        )

        # 1. Phase-2 projection after +135 char Phase-1 rename shift -> exact 4x single CAST, ZERO quad-nesting, Python/JS parity!
        p2_shift_xml = (
            '<mapper namespace="demo.p2">\n'
            '  <select id="qShift">\n'
            '    SELECT t.a, t.a, t.a, TRIM(t.amt_str) AS s1, TRIM(t.amt_str) AS s2 FROM dwd.t_acct_demo t\n'
            '    WHERE TRIM(t.amt_str) > \'0\' AND TRIM(t.amt_str) &lt; \'9\'\n'
            '  </select>\n'
            '</mapper>'
        )
        res_p2 = rewrite_xml_deterministic(p2_shift_xml, reg, XmlRewriteOptions())
        self.assertEqual(res_p2["rewritten_xml"].count("TRIM(CAST(t.tx_amt AS VARCHAR))"), 4)
        self.assertNotIn("CAST(CAST(", res_p2["rewritten_xml"])

        node_bin = shutil.which("node")
        if node_bin:
            root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            amt_p1 = [p for p in res_p2["patches"] if p.phase == 1 and p.original_text == "amt_str"]
            sel_minus_one = {p.patch_id for p in res_p2["patches"] if p.selected} - {amt_p1[0].patch_id}
            parity_payload = json.dumps(
                {
                    "orig": p2_shift_xml,
                    "patches": [p.to_dict() for p in res_p2["patches"]],
                    "py_full": res_p2["rewritten_xml"],
                    "sel_minus_one": sorted(sel_minus_one),
                    "py_minus_one": apply_patches(p2_shift_xml, res_p2["patches"], sel_minus_one),
                }
            )
            parity_js = (
                "import path from 'node:path'; import { pathToFileURL } from 'node:url';"
                "const d = JSON.parse(process.argv[2]);"
                "const { applySelectedPatchesDetailed } = await import(pathToFileURL(path.join(process.argv[1], 'static/js/views/code_adjust/rewrite_utils.js')).href);"
                "const f = applySelectedPatchesDetailed(d.orig, d.patches, new Set(d.patches.filter(p=>p.selected).map(p=>p.patch_id)));"
                "if (f.text !== d.py_full || f.skippedPhase2Ids.size !== 0) throw new Error('FULL_PARITY_FAIL');"
                "const m = applySelectedPatchesDetailed(d.orig, d.patches, new Set(d.sel_minus_one));"
                "if (m.text !== d.py_minus_one) throw new Error('UNCHECK_PARITY_FAIL');"
            )
            p_chk = subprocess.run(
                [node_bin, "--input-type=module", "-e", parity_js, root_dir, parity_payload],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(p_chk.returncode, 0, p_chk.stderr)

        # 2. Phase-2 crossing CDATA boundary escalates cleanly with ZERO ghost Phase-2 patches
        p2_cross = (
            '<mapper namespace="demo.cross">\n'
            '  <select id="qCross">\n'
            '    SELECT TRIM(a.<![CDATA[amt_str]]>) FROM dwd.t_acct_demo a\n'
            '  </select>\n'
            '</mapper>'
        )
        res_cross = rewrite_xml_deterministic(p2_cross, reg, XmlRewriteOptions())
        self.assertFalse(any(p.phase == 2 for p in res_cross["patches"]))
        self.assertTrue(any(a.category == "XML_EMBEDDED_SQL_REVIEW" and a.needs_llm for a in res_cross["advisories"]))

        # 3. MyBatis aliased <sql id>, <if>/<where> fragments, namespaced refid, and <resultMap><constructor>
        mb_frag = (
            '<mapper namespace="demo.m">\n'
            '  <resultMap id="CtorMap" type="Acct">\n'
            '    <constructor>\n'
            '      <idArg column="LEGACY_CUST" javaType="String" jdbcType="VARCHAR"/>\n'
            '      <arg column="AMT_STR" javaType="String" jdbcType="VARCHAR"/>\n'
            '    </constructor>\n'
            '  </resultMap>\n'
            '  <sql id="AliasedCols">a.legacy_cust, a.amt_str</sql>\n'
            '  <sql id="Conds"><if test="x != null">AND a.legacy_cust = #{x}</if></sql>\n'
            '  <sql id="WhereFrag"><where><if test="y != null">AND a.amt_str &lt; \'100\'</if></where></sql>\n'
            '  <select id="q1" resultMap="CtorMap">\n'
            '    SELECT <include refid="demo.m.AliasedCols"/> FROM dwd.t_acct_demo a\n'
            '    <where><include refid="Conds"/></where>\n'
            '  </select>\n'
            '  <select id="q2">SELECT a.legacy_cust FROM dwd.t_acct_demo a <include refid="WhereFrag"/></select>\n'
            '</mapper>'
        )
        res_mb = rewrite_xml_deterministic(mb_frag, reg, XmlRewriteOptions())
        self.assertIn('<idArg column="CUST_NO" javaType="String" jdbcType="VARCHAR"/>', res_mb["rewritten_xml"])
        self.assertIn('<arg column="TX_AMT" javaType="String" jdbcType="DECIMAL"/>', res_mb["rewritten_xml"])
        self.assertIn('<sql id="AliasedCols">a.cust_no, a.tx_amt</sql>', res_mb["rewritten_xml"])
        self.assertIn("AND a.cust_no = #{x}", res_mb["rewritten_xml"])
        self.assertIn("AND a.tx_amt &lt; 100", res_mb["rewritten_xml"])

        # 4. JBO embedded groupby / from / body select / JOIN O + fuzzy auto_apply_medium keyAttributes sync
        jbo_adv = (
            '<jbo><package name="p">\n'
            '  <class name="T_ACCT_DEMO" keyAttributes="ORGID">\n'
            '    <manager><managerProperties>\n'
            '      <property name="table" value="t_acct_demo"/>\n'
            '      <property name="groupby" value="O.legacy_cust"/>\n'
            '      <property name="from" value="t_acct_demo a JOIN other_t b ON a.legacy_cust = b.id"/>\n'
            '      <property name="select">O.legacy_cust, O.amt_str</property>\n'
            '      <property name="query" value="SELECT O.legacy_cust FROM other_t x JOIN O ON x.id = O.legacy_cust"/>\n'
            '    </managerProperties></manager>\n'
            '    <attributes><attribute name="orgId" label="机构" type="STRING" length="10"/></attributes>\n'
            '  </class>\n'
            '</package></jbo>'
        )
        res_jbo_adv = rewrite_xml_deterministic(jbo_adv, reg, XmlRewriteOptions(auto_apply_medium_confidence=True))
        self.assertIn('keyAttributes="ORG_NO"', res_jbo_adv["rewritten_xml"])
        self.assertIn('name="groupby" value="O.cust_no"', res_jbo_adv["rewritten_xml"])
        self.assertIn("ON a.cust_no = b.id", res_jbo_adv["rewritten_xml"])
        self.assertIn('<property name="select">O.cust_no, O.tx_amt</property>', res_jbo_adv["rewritten_xml"])
        self.assertIn("JOIN O ON x.id = O.cust_no", res_jbo_adv["rewritten_xml"])

        # 5. Expat GBK direct check + Gate 5c value-only bypass + Gate 6 <attribute> deletion + unselected MEDIUM isolation
        ok_gbk, err_gbk = _check_xml_well_formed_safe(
            '<?xml version="1.0" encoding="GBK"?><jbo><package name="p"><class name="T" label="中文"/></package></jbo>',
            allow_fragment_wrap=False,
        )
        self.assertTrue(ok_gbk, err_gbk)

        class _GateHub:
            def __init__(self, patches_resp: List[Dict[str, Any]]) -> None:
                self._p = patches_resp

            def resolve_provider_and_model(self, **kw):
                return (type("P", (), {"provider_id": "ds"})(), "DeepSeek-v4-flash")

            def chat_completion(self, **kw):
                return {"content": json.dumps({"patches": self._p, "notes": []}), "usage": {"total_tokens": 12}}

        gate_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<jbo><package name="p">\n'
            '  <class name="T_ACCT_DEMO" label="门禁测试" keyAttributes="STALE_OLD_KEY">\n'
            '    <manager><managerProperties><property name="table" value="t_acct_demo"/></managerProperties></manager>\n'
            '    <attributes>\n'
            '      <attribute name="LEGACY_CUST" label="客户1" type="STRING" length="16"/>\n'
            '      <attribute name="LEGACY_CUST" label="客户2" type="STRING" length="16"/>\n'
            '      <attribute name="MYSTERY_COL" label="未知" type="STRING" length="16"/>\n'
            '    </attributes>\n'
            '  </class>\n'
            '</package></jbo>'
        )
        det_gate = rewrite_xml_deterministic(gate_xml, reg, XmlRewriteOptions())
        hyb_gate = enhance_xml_rewrite_with_llm(
            original_xml=gate_xml,
            det_result=det_gate,
            registry=reg,
            llm_hub=_GateHub(
                [
                    # Value-only keyAttributes bypass attempt (TX_AMT not in <class> attributes!)
                    {"line": 3, "original_snippet": "STALE_OLD_KEY", "rewritten_snippet": "TX_AMT", "category": "STALE_KEY_REPAIR", "confidence": "HIGH", "reason": "value-only bypass"},
                    # Duplicate <attribute> deletion attempt via empty string
                    {"line": 7, "original_snippet": '      <attribute name="CUST_NO" label="客户2" type="STRING" length="32"/>', "rewritten_snippet": "", "category": "FUZZY_COL_RENAME", "confidence": "HIGH", "reason": "delete dup attr"},
                    # Unselected MEDIUM rename + dependent HIGH keyAttributes -> HIGH must be rejected!
                    {"line": 8, "original_snippet": 'name="MYSTERY_COL"', "rewritten_snippet": 'name="TX_AMT"', "category": "FUZZY_COL_RENAME", "confidence": "MEDIUM", "reason": "medium rename"},
                    {"line": 3, "original_snippet": 'keyAttributes="STALE_OLD_KEY"', "rewritten_snippet": 'keyAttributes="TX_AMT"', "category": "STALE_KEY_REPAIR", "confidence": "HIGH", "reason": "depends on unselected medium"},
                ]
            ),
        )
        # Only the standalone MEDIUM rename is accepted (unselected); all 3 dangerous patches are rejected!
        self.assertEqual(hyb_gate["llm_meta"]["accepted_patches"], 1)
        self.assertEqual(hyb_gate["llm_meta"]["rejected_patches"], 3)
        self.assertEqual(hyb_gate["rewritten_xml"].count("<attribute "), 3)
        self.assertIn('keyAttributes="STALE_OLD_KEY"', hyb_gate["rewritten_xml"])

        # 6. Zero-width Phase-1 patch order independence in Python apply_patches
        zw_src = '<class name="T" keyAttributes="">'
        pz = RewritePatch(patch_id="z", start=31, end=31, line=1, col=32, end_line=1, original_text="", replacement_text="CUST_NO", kind="XML_META_PK_SYNC", confidence="HIGH", source="DETERMINISTIC", selected=True, phase=1)
        pa = RewritePatch(patch_id="a", start=31, end=32, line=1, col=32, end_line=1, original_text='"', replacement_text='" ', kind="X", confidence="HIGH", source="DETERMINISTIC", selected=True, phase=1)
        self.assertEqual(apply_patches(zw_src, [pz, pa]), '<class name="T" keyAttributes="CUST_NO" >')
        self.assertEqual(apply_patches(zw_src, [pa, pz]), '<class name="T" keyAttributes="CUST_NO" >')

        # 7. Multi-connection metadata cache conflict guard (prevents cross-env corruption when connection_id == "")
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(private_root=tmp)
            ctx: PlatformContext = app.state.platform_ctx
            _activate_test_ctx(ctx)
            try:
                ctx.store.save_table_meta(
                    "conn-dev",
                    TableMeta(
                        schema_name="dwd",
                        table_name="t_env",
                        exists=True,
                        primary_keys=["ID"],
                        columns=[ColumnMeta(column_name="ID", data_type="varchar(16)", normalized_type="varchar(16)", is_primary_key=True, ordinal_position=1)],
                    ),
                )
                ctx.store.save_table_meta(
                    "conn-prod",
                    TableMeta(
                        schema_name="dwd",
                        table_name="t_env",
                        exists=True,
                        primary_keys=["ID"],
                        columns=[ColumnMeta(column_name="ID", data_type="varchar(64)", normalized_type="varchar(64)", is_primary_key=True, ordinal_position=1)],
                    ),
                )
                client = TestClient(app)
                env_xml = '<jbo><package name="p"><class name="T_ENV" keyAttributes="ID"><attributes><attribute name="ID" label="id" type="STRING" length="16"/></attributes></class></package></jbo>'
                r_all = client.post(
                    "/api/modules/standard_migrator/xml-rewrite/analyze",
                    json={"xml_text": env_xml, "sync_with_metadata": True},
                )
                self.assertEqual(r_all.status_code, 200)
                f_all = r_all.json()["files"][0]
                self.assertTrue(any(a["category"] == "XML_META_MULTI_CONN_CONFLICT" for a in f_all["advisories"]))
                self.assertEqual(len(f_all["patches"]), 0)

                r_prod = client.post(
                    "/api/modules/standard_migrator/xml-rewrite/analyze",
                    json={"xml_text": env_xml, "connection_id": "conn-prod", "sync_with_metadata": True},
                )
                self.assertEqual(r_prod.status_code, 200)
                self.assertIn('length="64"', r_prod.json()["files"][0]["rewritten_xml"])
            finally:
                ctx.close()

        # 8. Intervening attributes between type & length/scale must NEVER clobber XML_ATTR_RENAME or XML_LABEL_SYNC
        reg_inter = ChangeRegistry.from_effective_mappings(
            [
                {
                    "schema_name": "dwd",
                    "table_name": "t_acct_demo",
                    "original_col_name": "legacy_cust",
                    "current_col_name": "cust_no",
                    "original_col_type": "varchar(16)",
                    "current_col_type": "varchar(64)",
                    "original_col_comment": "旧客户",
                    "current_col_comment": "标准客户号",
                    "name_changed": True,
                    "type_changed": True,
                    "comment_changed": True,
                    "highest_risk_level": "L1",
                },
                {
                    "schema_name": "dwd",
                    "table_name": "t_acct_demo",
                    "original_col_name": "amt_str",
                    "current_col_name": "tx_amt",
                    "original_col_type": "varchar(50)",
                    "current_col_type": "numeric(18,2)",
                    "name_changed": True,
                    "type_changed": True,
                    "highest_risk_level": "L1",
                },
                {
                    "schema_name": "dwd",
                    "table_name": "t_acct_demo",
                    "original_col_name": "ratio_dec",
                    "current_col_name": "ratio_dbl",
                    "original_col_type": "numeric(18,2)",
                    "current_col_type": "double precision",
                    "name_changed": True,
                    "type_changed": True,
                    "highest_risk_level": "L2",
                },
            ]
        )
        inter_xml = (
            '<jbo><package name="p"><class name="T_ACCT_DEMO" keyAttributes="LEGACY_CUST">\n'
            '  <attributes>\n'
            '    <attribute type="STRING" name="LEGACY_CUST" label="旧客户" length="16"/>\n'
            '    <attribute type="STRING" name="AMT_STR" length="50"/>\n'
            '    <attribute type="DECIMAL" name="RATIO_DEC" length="18" scale="2"/>\n'
            '  </attributes>\n'
            '</class></package></jbo>'
        )
        res_inter = rewrite_xml_deterministic(
            inter_xml, reg_inter, XmlRewriteOptions(rewrite_types=True, rewrite_comments=True)
        )
        out_inter = res_inter["rewritten_xml"]
        self.assertIn('keyAttributes="CUST_NO"', out_inter)
        self.assertIn('<attribute type="STRING" name="CUST_NO" label="标准客户号" length="64"/>', out_inter)
        self.assertIn('<attribute type="DECIMAL" name="TX_AMT" length="18" scale="2"/>', out_inter)
        self.assertIn('<attribute type="DOUBLE" name="RATIO_DBL"/>', out_inter)
        self.assertTrue(_check_xml_well_formed_safe(out_inter)[0])
        # Second pass must be 100% idempotent
        res_inter_2 = rewrite_xml_deterministic(
            out_inter, reg_inter, XmlRewriteOptions(rewrite_types=True, rewrite_comments=True)
        )
        self.assertEqual(res_inter_2["rewritten_xml"], out_inter)
        self.assertEqual(len(res_inter_2["patches"]), 0)

        # 9. MyBatis <foreach> with SQL predicates + quoted table host alias for <include> + JBO <property name="from" value="O ..."/>
        mb_fe_quoted = (
            '<mapper namespace="demo.fe">\n'
            '  <sql id="QuotedWhere">AND a.legacy_cust = #{cid}</sql>\n'
            '  <select id="qBatch">\n'
            '    SELECT a.legacy_cust FROM "dwd"."t_acct_demo" a\n'
            '    <where>\n'
            '      <include refid="QuotedWhere"/>\n'
            '      AND a.legacy_cust IN <foreach collection="ids" item="id" open="(" close=")" separator=",">#{id}</foreach>\n'
            '      AND <foreach collection="items" item="it" open="(" close=")" separator=" OR ">'
            '(a.legacy_cust = #{it.c} AND a.amt_str = \'100\')</foreach>\n'
            '    </where>\n'
            '  </select>\n'
            '</mapper>'
        )
        res_fe = rewrite_xml_deterministic(mb_fe_quoted, reg, XmlRewriteOptions(profile="mybatis"))
        self.assertIn('<sql id="QuotedWhere">AND a.cust_no = #{cid}</sql>', res_fe["rewritten_xml"])
        self.assertIn('(a.cust_no = #{it.c} AND a.tx_amt = 100)', res_fe["rewritten_xml"])
        self.assertIn('>#{id}</foreach>', res_fe["rewritten_xml"])

        jbo_from_o = (
            '<jbo><package name="p"><class name="T_ACCT_DEMO" keyAttributes="LEGACY_CUST">\n'
            '  <manager><managerProperties>\n'
            '    <property name="table" value="t_acct_demo"/>\n'
            '    <property name="from" value="O LEFT JOIN other_t b ON O.legacy_cust = b.id"/>\n'
            '  </managerProperties></manager>\n'
            '  <attributes><attribute name="LEGACY_CUST" label="客户" type="STRING" length="16"/></attributes>\n'
            '</class></package></jbo>'
        )
        res_from_o = rewrite_xml_deterministic(jbo_from_o, reg, XmlRewriteOptions())
        self.assertIn('value="O LEFT JOIN other_t b ON O.cust_no = b.id"', res_from_o["rewritten_xml"])

        # 10. Expat security & strict fragment guards (DTD quoted > bypass, inter-element stray text, benign comment, BOM fragment)
        self.assertFalse(_check_xml_well_formed_safe('<!DOCTYPE root SYSTEM "a>b" [ <!ELEMENT root ANY> ]><root/>', allow_fragment_wrap=True)[0])
        self.assertFalse(_check_xml_well_formed_safe('<class name="A"/> GARBAGE <class name="B"/>', allow_fragment_wrap=True)[0])
        self.assertTrue(_check_xml_well_formed_safe('<!-- <!DOCTYPE foo [ ]> --><root/>', allow_fragment_wrap=True)[0])
        self.assertTrue(_check_xml_well_formed_safe('\ufeff<class name="A"/>\n<class name="B"/>', allow_fragment_wrap=True)[0])
        self.assertFalse(_check_xml_well_formed_safe('\ufeff<?xml version="1.0"?><a/><b/>', allow_fragment_wrap=True)[0])


if __name__ == "__main__":
    unittest.main()
