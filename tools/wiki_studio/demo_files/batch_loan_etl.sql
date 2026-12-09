-- =========================================================================
-- 启明商业银行 · 信贷合同日终聚合与 EAST 监管报送 ETL 脚本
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
