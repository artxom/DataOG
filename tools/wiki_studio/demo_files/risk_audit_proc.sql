-- =========================================================================
-- 启明商业银行 · 信贷资产风险分类日终核算存储过程 (GaussDB DWS 9.1)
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
