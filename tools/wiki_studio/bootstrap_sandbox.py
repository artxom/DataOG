"""构建 100% 隔离的 Data.O.G Wiki 实景录制沙箱环境 (bootstrap_wiki_sandbox.py).

- 仅写入 scratch 目录，绝不修改 demo_sandbox/.demo_home 或用户本机 ~/.dataog
- 预装：双国发银行工作区（活库 + 150 表中台）、3 活库凭据、离线初始化知识包、
  本地录制专用大模型配置、真实本地 Git 团队同步仓库（含多条分片历史提交）、
  以及面向 Step 4 / AI 助手的真实金融 SQL / XML 示范脚本。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tools.wiki_studio.paths import DEMO_FILES_DIR as DEMO_FILES, REPO_ROOT, get_work_root
WIKI_HOME = get_work_root("wiki_dataog_home")
VCS_BARE_REPO = Path("/tmp/guofa-bank-git/dataog-workspace.git")


def _write_demo_files() -> None:
    DEMO_FILES.mkdir(parents=True, exist_ok=True)

    (DEMO_FILES / "batch_loan_etl.sql").write_text(
        """-- =========================================================================
-- 国发银行 · 信贷合同日终聚合与 EAST 监管报送 ETL 脚本
-- 表范围: dwd_bank.dwd_loan_contract / dwd_bank.dwd_cust_base_info
-- 说明: 贯标前遗留中文拼音字段名与字符型日期字段，贯标后由 Data.O.G 自动调整
-- =========================================================================

WITH active_contracts AS (
    SELECT
        c.htbh,
        c.cust_id,
        c.dkje,
        c.zxlv,
        c.sign_dt_str,
        b.khbh,
        b.cust_nm,
        b.zjhm
    FROM dwd_bank.dwd_loan_contract c
    INNER JOIN dwd_bank.dwd_cust_base_info b
        ON c.cust_id = b.khbh
    WHERE c.sign_dt_str >= '2026-01-01'
      AND c.sign_dt_str <> ''
      AND c.dkje > 100000
      AND c.zxlv IS NOT NULL
)
INSERT INTO ads_reg.ads_east_credit_daily (
    contract_no,
    cust_no,
    cust_name,
    id_no,
    loan_amount,
    exec_rate,
    sign_date
)
SELECT
    a.htbh AS contract_no,
    a.khbh AS cust_no,
    a.cust_nm AS cust_name,
    a.zjhm AS id_no,
    COALESCE(a.dkje, 0) AS loan_amount,
    COALESCE(a.zxlv, 0.045) AS exec_rate,
    a.sign_dt_str AS sign_date
FROM active_contracts a
ORDER BY a.sign_dt_str DESC, a.dkje DESC;

-- 统计各客户近一年大额合同汇总
SELECT
    htbh,
    sign_dt_str,
    SUM(dkje) AS total_loan_amt,
    AVG(zxlv) AS avg_exec_rate
FROM dwd_bank.dwd_loan_contract
WHERE sign_dt_str BETWEEN '2026-01-01' AND '2026-12-31'
  AND htbh LIKE 'HT2026%'
GROUP BY htbh, sign_dt_str;
""",
        encoding="utf-8",
    )

    (DEMO_FILES / "jbo_loan_contract.xml").write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<!-- 国发银行信贷核心 Amarsoft JBO 实体映射配置 -->
<jbo>
  <package name="jbo.guofa.loan">
    <class name="LOAN_CONTRACT" label="信贷合同主表" table="dwd_loan_contract" keyAttributes="htbh">
      <attributes>
        <attribute name="htbh" label="贷款合同编号" type="STRING" length="40" />
        <attribute name="cust_id" label="客户编号" type="STRING" length="32" />
        <attribute name="dkje" label="合同金额" type="DOUBLE" length="18" scale="2" />
        <attribute name="zxlv" label="执行年利率" type="DOUBLE" length="10" scale="6" />
        <attribute name="sign_dt_str" label="签约日期" type="STRING" length="10" />
      </attributes>
      <manager>
        <managerProperties>
          <property name="querySql" value="SELECT O.htbh, O.cust_id, O.dkje, O.zxlv, O.sign_dt_str FROM O WHERE O.sign_dt_str &gt;= :startDate AND O.dkje &gt; 0 ORDER BY O.sign_dt_str DESC" />
        </managerProperties>
      </manager>
    </class>
  </package>
</jbo>
""",
        encoding="utf-8",
    )

    (DEMO_FILES / "LoanContractMapper.xml").write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE mapper PUBLIC "-//mybatis.org//DTD Mapper 3.0//EN" "http://mybatis.org/dtd/mybatis-3-mapper.dtd">
<mapper namespace="com.guofabank.credit.mapper.LoanContractMapper">

  <resultMap id="LoanContractResultMap" type="com.guofabank.credit.entity.LoanContract">
    <id column="htbh" property="contractNo" jdbcType="VARCHAR" />
    <result column="cust_id" property="custId" jdbcType="VARCHAR" />
    <result column="dkje" property="loanAmt" jdbcType="DECIMAL" />
    <result column="zxlv" property="execIntRate" jdbcType="DECIMAL" />
    <result column="sign_dt_str" property="signDate" jdbcType="VARCHAR" />
  </resultMap>

  <sql id="Base_Column_List">
    htbh, cust_id, dkje, zxlv, sign_dt_str
  </sql>

  <select id="selectLargeContracts" resultMap="LoanContractResultMap">
    SELECT
      <include refid="Base_Column_List" />
    FROM dwd_bank.dwd_loan_contract
    <where>
      <if test="minAmt != null">
        AND dkje &gt;= #{minAmt}
      </if>
      <if test="startDt != null and startDt != ''">
        AND sign_dt_str &gt;= #{startDt}
      </if>
    </where>
    ORDER BY dkje DESC
  </select>

</mapper>
""",
        encoding="utf-8",
    )

    (DEMO_FILES / "risk_audit_proc.sql").write_text(
        """-- =========================================================================
-- 国发银行 · 信贷资产风险分类日终核算存储过程 (GaussDB DWS 9.1)
-- 用于 AI 助手静态血缘 DAG、隐患雷达与 /goal 深度审计演示
-- =========================================================================
CREATE OR REPLACE PROCEDURE dwd_bank.sp_calc_credit_risk_daily(IN p_stat_dt VARCHAR(10))
AS
DECLARE
    v_batch_cnt BIGINT := 0;
BEGIN
    -- S1: 清理目标汇总表当日数据（存在缺少分区过滤隐患）
    DELETE FROM ads_reg.ads_east_credit_daily WHERE stat_dt = p_stat_dt;

    -- S2: 临时汇总隐匿不良与高危贷款余额
    CREATE TEMP TABLE tmp_risk_agg AS
    WITH base_receipt AS (
        SELECT
            r.receipt_no,
            r.cust_id,
            r.branch_id,
            r.manager_id,
            r.five_class_cd,
            r.overdue_days,
            r.loan_bal_amt,
            r.disburse_dt
        FROM dwd_bank.dwd_loan_receipt r
        WHERE r.disburse_dt >= 20260101
    ),
    cust_dim AS (
        SELECT
            c.khbh,
            c.cust_nm,
            c.cert_type_cd,
            c.vip_tier_cd
        FROM dwd_bank.dwd_cust_base_info c
    )
    SELECT
        b.branch_id,
        b.cust_id,
        c.cust_nm,
        COUNT(*) AS receipt_cnt,
        SUM(b.loan_bal_amt) AS total_bal_amt,
        SUM(CASE WHEN b.overdue_days > 180 AND b.five_class_cd = '10' THEN b.loan_bal_amt ELSE 0 END) AS hidden_npl_amt
    FROM base_receipt b
    LEFT JOIN cust_dim c ON b.cust_id = c.khbh
    GROUP BY b.branch_id, b.cust_id, c.cust_nm;

    -- S3: 写入监管报送结果表（存在 SELECT * 列顺序风险）
    INSERT INTO ads_reg.ads_east_credit_daily
    SELECT * FROM tmp_risk_agg;

    -- S4: 更新审计批次计数
    SELECT COUNT(*) INTO v_batch_cnt FROM tmp_risk_agg;
    DROP TABLE IF EXISTS tmp_risk_agg;
END;
/
""",
        encoding="utf-8",
    )


def _setup_git_remote() -> None:
    if VCS_BARE_REPO.exists():
        shutil.rmtree(VCS_BARE_REPO)
    VCS_BARE_REPO.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(VCS_BARE_REPO)], check=True, stdout=subprocess.DEVNULL)


def _reset_wiki_plugin_schemas() -> None:
    """清理并重建供插件演示使用的隔离目标 Schema（幂等，避免重复录制残留脏表）."""
    import psycopg2

    conn = psycopg2.connect(
        "host=127.0.0.1 port=15432 dbname=guofa_dws user=dws_admin password=DemoDws@2026"
    )
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("DROP SCHEMA IF EXISTS tmp_ddl_sync CASCADE;")
            cur.execute("CREATE SCHEMA tmp_ddl_sync;")
            cur.execute("DROP SCHEMA IF EXISTS tmp_wiki_mig CASCADE;")
            cur.execute("CREATE SCHEMA tmp_wiki_mig;")
            # 清理历史演示残留的备份表与复制日期数据，保证重录幂等
            cur.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'dwd_bank' AND table_name LIKE 'dwd_acct_swap_demo__bak_%';"
            )
            for (bak_tbl,) in cur.fetchall():
                cur.execute(f'DROP TABLE IF EXISTS dwd_bank."{bak_tbl}" CASCADE;')
            cur.execute("DELETE FROM dws_bank.dws_branch_deposit_loan_d WHERE stat_dt > DATE '2026-10-15';")
            cur.execute("DELETE FROM dws_bank.dws_overdue_five_class_d WHERE stat_dt > DATE '2026-10-15';")
            cur.execute("DROP SCHEMA IF EXISTS core_bank_ods CASCADE;")
            cur.execute("DROP TABLE IF EXISTS public.t_core_branch CASCADE;")
            cur.execute("DROP TABLE IF EXISTS public.t_core_customer CASCADE;")
            cur.execute("DELETE FROM dwd_bank.dwd_org_branch_info WHERE branch_id LIKE 'BR9%';")
    finally:
        conn.close()


def main() -> None:
    # 1. 复原 3 引擎活库靶表（确保 dwd_loan_contract & dwd_acct_swap_demo 为初始状态）
    print("[1/5] 复原 DWS 活库靶表为干净初始态...", flush=True)
    subprocess.run(
        [sys.executable, str(REPO_ROOT / "demo_sandbox" / "sandbox_ctl.py"), "reset", "--dws-only"],
        check=True,
    )
    _reset_wiki_plugin_schemas()

    # 2. 克隆 demo_sandbox/.demo_home 到完全隔离的 WIKI_HOME
    print("[2/5] 克隆隔离录制私有目录 wiki_dataog_home...", flush=True)
    if WIKI_HOME.exists():
        shutil.rmtree(WIKI_HOME)
    shutil.copytree(REPO_ROOT / "demo_sandbox" / ".demo_home", WIKI_HOME)
    # 清理潜在旧 vcs 缓存
    rt_vcs = WIKI_HOME / "rt_vcs"
    if rt_vcs.exists():
        shutil.rmtree(rt_vcs)
    rt_vcs.mkdir(parents=True, exist_ok=True)

    # 3. 写入示范 SQL / XML 脚本
    print("[3/5] 生成金融示范 SQL/XML 脚本...", flush=True)
    _write_demo_files()
    _setup_git_remote()

    # 4. 通过正式 PlatformContext 配置知识库、本地录制 AI 网关与实时 Git 分片同步
    print("[4/5] 预装离线知识库、AI 网关与团队 Git 分片仓库...", flush=True)
    os.environ["DATAOG_HOME"] = str(WIKI_HOME)
    from core.platform.context import PlatformContext

    ctx = PlatformContext(private_root=str(WIKI_HOME))
    try:
        # 若尚未激活，自动调用本机开发态 keygen 完成离线演示激活
        if not ctx.license_hub.get_auth_status().get("authorized"):
            keygen_bin = REPO_ROOT / "keygen" / "DataOG_Keygen"
            if keygen_bin.is_file():
                code = subprocess.check_output(
                    [str(keygen_bin), "--global", "--days", "365", "--quiet"],
                    text=True,
                ).strip()
                ctx.license_hub.activate(code)

        # 切换至「国发银行 · 活库现场演练工作区」确保默认就位
        wss = ctx.workspace_hub.list_workspaces()
        live_ws = next((w for w in wss if "活库" in w["name"]), None)
        if live_ws and not live_ws["is_active"]:
            ctx.workspace_hub.switch_workspace(live_ws["workspace_id"])

        # 保存本地录制专用 DeepSeek 网关（指向 127.0.0.1:18099）
        ctx.llm_hub.save_provider(
            {
                "name": "DeepSeek · 国发金融内网网关",
                "base_url": "http://127.0.0.1:18099/v1",
                "api_key": "sk-guofa-demo-2026-wiki-local",
                "default_model": "deepseek-reasoner",
                "models": ["deepseek-reasoner", "deepseek-chat"],
                "enabled": True,
            },
            provider_id="deepseek",
        )

        # 导入官方全量离线初始化知识包 (DWS 9.1 + Inceptor 9.x + PGSQL 19)
        kb_pack = REPO_ROOT / "knowledge_packs" / "packs" / "DataOG_KB_ALL_STARTER.json.gz"
        if kb_pack.is_file():
            kb_res = ctx.knowledge_hub.import_pack_bytes(kb_pack.read_bytes(), overwrite_existing=True)
            print(f"  [OK] 离线知识库导入: {kb_res.get('imported_docs', kb_res)}", flush=True)

        # 保存一条团队共享动态适配模板（不覆盖 DWS 默认原样直通，便于视频中现场试算与切换）
        ctx.standard_catalog.save_adaptation_policy(
            {
                "name": "国发银行 · UTF-8 1:3 字符扩容 + 编码免扩",
                "description": "面向 UTF-8 字节语义库，中文字符型自动按 3 倍扩容，CHAR(1) 与编码/指示器类保持原长",
                "char_scale_enabled": True,
                "char_multiplier": 3.0,
                "char_apply_types": ["VARCHAR", "VARCHAR2", "CHARACTER VARYING"],
                "char_max_length": 4000,
                "char_overflow_type": "TEXT",
                "preserve_national_char": True,
                "type_mappings": [],
                "rules": [
                    {
                        "id": "r_flag_1",
                        "name": "单字符标志位保持原长",
                        "enabled": True,
                        "match": {"base_types": ["CHAR", "VARCHAR"], "max_len": 1},
                        "action": {"mode": "keep_raw", "multiplier": 1.0},
                    },
                    {
                        "id": "r_code_keep",
                        "name": "编码/代码类纯 ASCII 不扩容",
                        "enabled": True,
                        "match": {
                            "base_types": ["VARCHAR", "VARCHAR2", "CHAR"],
                            "data_categories": ["编码类", "代码类", "指示器类"],
                        },
                        "action": {"mode": "keep_raw", "multiplier": 1.0},
                    },
                ],
            }
        )

        # 准备 v5.1.0「数据比对」演练态：13 对归入默认星环→DWS链路，保留 2 对在「历史未归属收件箱」便于现场演示一键反查归组
        from modules.cross_comparator.service import CrossComparatorService

        cmp_svc = CrossComparatorService(ctx)
        cmp_ov = cmp_svc.get_overview_state()
        act_lk = (cmp_ov.get("active_link") or {}).get("link_id") or "link_default"
        unassigned = cmp_svc.list_unassigned_pairs() or []
        if len(unassigned) > 2:
            priority_keep = ("dwd_loan_receipt", "dwd_cust_base_info", "dwd_loan_contract", "dwd_acct_deposit_info")
            ordered = sorted(
                unassigned,
                key=lambda r: (
                    0 if any(pk in str(r.get("target_table") or "") for pk in priority_keep) else 1,
                    str(r.get("std_table_key") or ""),
                ),
            )
            assign_keys = [str(r["std_table_key"]) for r in ordered[:-2]]
            cmp_svc.batch_move_table_pairs(assign_keys, target_link_id=act_lk)
            print(
                f"  [OK] 数据比对链路就绪: {len(assign_keys)} 对已归入 {act_lk}, 保留 2 对在历史未归属收件箱",
                flush=True,
            )

        # 配置本地 Git 分片版本同步并完成首次初始化提交 + 第 2 次业务基线提交（形成真实可回退版本历史）
        ctx.vcs_sync_hub.save_config(
            {
                "enabled": True,
                "provider": "git",
                "repo_url": str(VCS_BARE_REPO),
                "branch": "main",
                "auth_mode": "none",
                "auto_sync_interval_min": 15,
                "conflict_strategy": "merge_newer",
                "include_metadata_cache": True,
                "author_name": "国发数仓架构师",
                "author_email": "architect@guofabank.demo",
            },
            sync_immediately=False,
        )
        c1 = ctx.vcs_sync_hub.force_commit(message="init: 国发银行信创数仓 164 条标准字典与活库拓扑基线", force=True)
        print(f"  [OK] Git 分片提交 #1: {c1.get('revision', c1.get('ok'))}", flush=True)
        c2 = ctx.vcs_sync_hub.force_commit(message="feat: 完成 dwd_bank 核心表绑标与 15 对跨环境映射校准", force=True)
        print(f"  [OK] Git 分片提交 #2: {c2.get('revision', c2.get('ok'))}", flush=True)

        print(
            f"[5/5] 录制沙箱准备完毕! HOME={WIKI_HOME} 授权={ctx.license_hub.get_auth_status().get('authorized')} "
            f"工作区={len(ctx.workspace_hub.list_workspaces())} "
            f"标准={ctx.standard_catalog.get_summary().get('total_count', '?')}",
            flush=True,
        )
    finally:
        ctx.close()


if __name__ == "__main__":
    main()
