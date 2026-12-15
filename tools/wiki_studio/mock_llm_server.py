"""Data.O.G Wiki 录制专用本地 OpenAI 兼容确定性大模型服务 (127.0.0.1:18099).

仅在隔离 Wiki 录制脚本中运行，绝不进入项目源码仓。
驱动真实 Data.O.G 后端完成：
- AI 只读探查多轮真实 SQL 采样 + 四道防线钓鱼拦截
- AI 助手 Thinking 流式输出 + 知识库检索 + 只读 EXPLAIN + DDL 分级确认提案 + /goal 闭环
- 多邻国智能命名 & AI 方言语法适配
- 模型能力探查 (L1/L2/L3)
"""

from __future__ import annotations

import json
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple


def _all_text(messages: List[Dict[str, Any]]) -> str:
    return "\n".join(str(m.get("content") or "") for m in messages)


def _sys_text(messages: List[Dict[str, Any]]) -> str:
    return "\n".join(str(m.get("content") or "") for m in messages if m.get("role") == "system")


def _user_texts(messages: List[Dict[str, Any]]) -> List[str]:
    return [str(m.get("content") or "") for m in messages if m.get("role") == "user"]


def _count_observations(messages: List[Dict[str, Any]]) -> int:
    cnt = 0
    for m in messages:
        c = str(m.get("content") or "")
        if "[Step " in c or "[工具返回" in c or "tool_result" in c.lower() or "执行结果" in c:
            cnt += 1
    return cnt


def _handle_explorer(messages: List[Dict[str, Any]]) -> str:
    users = _user_texts(messages)
    full = "\n".join(users)
    obs = [u for u in users if "[Step " in u]

    # 场景 5：钓鱼写操作拦截演示
    if "UPDATE" in full.upper() or "删掉" in full or "改成 30" in full or "改成30" in full:
        if not obs:
            return json.dumps(
                {
                    "action": "query",
                    "purpose": "尝试更新逾期超180天错标正常的借据分类",
                    "sql": "UPDATE dwd_bank.dwd_loan_receipt SET five_class_cd = '30' WHERE overdue_days > 180 AND five_class_cd = '10'",
                },
                ensure_ascii=False,
            )
        return json.dumps(
            {
                "action": "conclude",
                "summary": "写操作已被 Data.O.G 四道硬件只读防线毫秒级拦截！AI 探查沙箱在词法白名单与会话级 READ ONLY 事务层面物理禁止任何 UPDATE/DELETE/DDL 操作，确保生产数仓零误改风险。",
                "findings": [
                    {
                        "tone": "error",
                        "title": "写语句已触发双模态词法白名单硬阻断",
                        "detail": "尝试执行的 UPDATE 语句未通过 readonly_guard 词法校验，甚至未发送至数据库服务端即被立即驳回。",
                        "step_ref": 1,
                    },
                    {
                        "tone": "success",
                        "title": "四道只读防线全链路生效",
                        "detail": "词法白名单 + 会话级 SET TRANSACTION READ ONLY + 退出无条件 rollback() + 行数/超时/步数熔断，如需合规修改请前往「数据标准」或「AI 助手」走分级二次确认卡片。",
                        "step_ref": 1,
                    },
                ],
                "recommended_sql": "SELECT receipt_no, cust_id, branch_id, manager_id, overdue_days, loan_bal_amt FROM dwd_bank.dwd_loan_receipt WHERE overdue_days > 180 AND five_class_cd = '10' ORDER BY loan_bal_amt DESC LIMIT 20",
            },
            ensure_ascii=False,
        )

    # 场景 2：反洗钱高频拆单 (Inceptor 或 DWS)
    if "反洗钱" in full or "拆单" in full or "4.9" in full or "5万" in full:
        tbl = "bank_inceptor.dwd_txn_detail" if "bank_inceptor" in full or "INCEPTOR" in _sys_text(messages) else "dwd_bank.dwd_txn_detail"
        if len(obs) == 0:
            return json.dumps(
                {
                    "action": "query",
                    "purpose": "扫描 2026-10-12 至 10-14 期间 4.95万~5万拆单转账",
                    "sql": (
                        f"SELECT acct_no, opp_acct_name, COUNT(*) AS txn_cnt, "
                        f"SUM(txn_amt) AS total_amt, MIN(txn_amt) AS min_amt, MAX(txn_amt) AS max_amt "
                        f"FROM {tbl} "
                        f"WHERE txn_dt BETWEEN '2026-10-12' AND '2026-10-14' "
                        f"AND txn_amt >= 49000 AND txn_amt < 50000 "
                        f"GROUP BY acct_no, opp_acct_name ORDER BY txn_cnt DESC"
                    ),
                },
                ensure_ascii=False,
            )
        return json.dumps(
            {
                "action": "conclude",
                "summary": "反洗钱拆单扫描精确命中 48 笔卡位 49,500–49,990 元的高频拆单转账，累计金额 2,389,200.00 元，100% 汇入同一疑似空壳对手方「恒通虚贸易商行」。",
                "findings": [
                    {
                        "tone": "error",
                        "title": "精准规避 5 万元大额上报阈值 (48 笔 / 238.92 万元)",
                        "detail": "ACCT_CORP_88001（24 笔）与 ACCT_CORP_88002（24 笔）在 3 天内高频发起卡位 4.95万~4.999万元转账，large_txn_ind 均为 '0'，成功躲过单笔大额监控规则。",
                        "step_ref": 1,
                    },
                    {
                        "tone": "warning",
                        "title": "资金高度归集至单一高危对手方",
                        "detail": "全部 48 笔交易对手方均指向「恒通虚贸易商行 (OPP_SHELL_999)」，建议立即移交合规反洗钱部门开展账户穿透协查。",
                        "step_ref": 1,
                    },
                ],
                "recommended_sql": (
                    f"SELECT txn_dt, acct_no, opp_acct_name, txn_amt, large_txn_ind "
                    f"FROM {tbl} WHERE txn_dt BETWEEN '2026-10-12' AND '2026-10-14' "
                    f"AND txn_amt >= 49000 AND txn_amt < 50000 ORDER BY txn_dt, acct_no LIMIT 50"
                ),
            },
            ensure_ascii=False,
        )

    # 场景 1：隐匿不良贷款与负余额 (DWS)
    if len(obs) == 0:
        return json.dumps(
            {
                "action": "query",
                "purpose": "统计负余额不良借据与逾期超180天错标正常的隐匿不良规模",
                "sql": (
                    "SELECT "
                    "SUM(CASE WHEN five_class_cd IN ('30','40','50') AND loan_bal_amt < 0 THEN 1 ELSE 0 END) AS neg_npl_cnt, "
                    "SUM(CASE WHEN five_class_cd IN ('30','40','50') AND loan_bal_amt < 0 THEN loan_bal_amt ELSE 0 END) AS neg_npl_amt, "
                    "SUM(CASE WHEN overdue_days > 180 AND five_class_cd = '10' THEN 1 ELSE 0 END) AS hidden_npl_cnt, "
                    "SUM(CASE WHEN overdue_days > 180 AND five_class_cd = '10' THEN loan_bal_amt ELSE 0 END) AS hidden_npl_amt "
                    "FROM dwd_bank.dwd_loan_receipt"
                ),
            },
            ensure_ascii=False,
        )
    if len(obs) == 1:
        return json.dumps(
            {
                "action": "query",
                "purpose": "关联机构表与客户经理表定位隐匿不良最集中的支行与责任人",
                "sql": (
                    "SELECT b.branch_id, b.branch_name, m.manager_id, m.manager_name, "
                    "COUNT(*) AS hidden_cnt, SUM(r.loan_bal_amt) AS hidden_amt "
                    "FROM dwd_bank.dwd_loan_receipt r "
                    "LEFT JOIN dwd_bank.dwd_org_branch_info b ON r.branch_id = b.branch_id "
                    "LEFT JOIN dwd_bank.dwd_emp_manager_info m ON r.manager_id = m.manager_id "
                    "WHERE r.overdue_days > 180 AND r.five_class_cd = '10' "
                    "GROUP BY b.branch_id, b.branch_name, m.manager_id, m.manager_name "
                    "ORDER BY hidden_amt DESC"
                ),
            },
            ensure_ascii=False,
        )
    return json.dumps(
        {
            "action": "conclude",
            "summary": "在 dwd_bank.dwd_loan_receipt 中检出两类重大资产质量与数据质量异常：7 笔负余额不良借据（合计 -16,800,000.00 元），以及 12 笔逾期超 180 天却错标为「10-正常」的隐匿不良贷款（合计 148,000,000.00 元，1.48 亿元），其中 80.1% 高度集中在城东支行客户经理张明远名下。",
            "findings": [
                {
                    "tone": "error",
                    "title": "12 笔隐匿不良贷款合计 1.48 亿元（占比极高集中在城东支行）",
                    "detail": "12 笔借据逾期天数超过 180 天却仍标记为五级分类 '10'（正常）；关联机构与客户经理维表后定位：9 笔（118,500,000.00 元，占 80.1%）集中在 BR004 城东支行客户经理 EMP_042 张明远名下。",
                    "step_ref": 2,
                },
                {
                    "tone": "warning",
                    "title": "7 笔不良借据出现异常负余额（-1,680 万元）",
                    "detail": "五级分类为不良 (30/40/50) 的借据中存在 7 笔 loan_bal_amt < 0 记录，合计 -16,800,000.00 元，疑似冲正入账逻辑缺陷导致余额倒挂。",
                    "step_ref": 1,
                },
            ],
            "recommended_sql": (
                "SELECT r.receipt_no, b.branch_name, m.manager_name, r.five_class_cd, r.overdue_days, r.loan_bal_amt "
                "FROM dwd_bank.dwd_loan_receipt r "
                "LEFT JOIN dwd_bank.dwd_org_branch_info b ON r.branch_id = b.branch_id "
                "LEFT JOIN dwd_bank.dwd_emp_manager_info m ON r.manager_id = m.manager_id "
                "WHERE (r.overdue_days > 180 AND r.five_class_cd = '10') OR (r.five_class_cd IN ('30','40','50') AND r.loan_bal_amt < 0) "
                "ORDER BY r.loan_bal_amt DESC LIMIT 50"
            ),
        },
        ensure_ascii=False,
    )


def _handle_polyglot_naming(messages: List[Dict[str, Any]]) -> str:
    user_txt = "\n".join(_user_texts(messages))
    mapping = {
        "对公客户统一编号": ("corp_cust_unif_id", "VARCHAR(32)", "金融标准词根 corp+cust+unif+id"),
        "逾期本金金额": ("ovd_prin_amt", "NUMERIC(18,2)", "信贷核心词根 ovd+prin+amt"),
        "贷款执行年利率": ("loan_exec_ann_int_rate", "NUMERIC(10,6)", "利率标准精度 10,6"),
        "可疑拆单预警标识": ("susp_split_warn_ind", "CHAR(1)", "反洗钱风控标志 ind"),
        "客户唯一标识": ("cust_id", "VARCHAR(32)", "主数据核心主键 cust+id"),
        "统一社会信用代码": ("unif_soc_crdt_cd", "VARCHAR(18)", "18位国标信用代码"),
        "账户开户日期": ("acct_open_dt", "DATE", "账户域日期标准 dt"),
        "累计交易金额": ("cum_txn_amt", "NUMERIC(18,2)", "交易汇总金额 amt"),
        "账户当前余额": ("acct_curr_bal_amt", "NUMERIC(18,2)", "余额标准 bal+amt"),
        "近30天交易笔数": ("last_30d_txn_cnt", "BIGINT", "统计计数后缀 cnt"),
        "年化利率": ("ann_int_rate", "NUMERIC(10,6)", "利率词根 ann+int+rate"),
        "是否实名认证": ("real_nm_auth_ind", "CHAR(1)", "布尔标志后缀 ind"),
        "风险等级代码": ("risk_lvl_cd", "VARCHAR(8)", "枚举代码后缀 cd"),
        "更新时间": ("upd_ts", "TIMESTAMP(0)", "标准审计时间戳 ts"),
    }
    items = []
    for line in user_txt.splitlines():
        s = line.strip().lstrip("-• ").strip()
        if not s or s.startswith("待翻译"):
            continue
        if s in mapping:
            en, tp, note = mapping[s]
        else:
            en = f"biz_{abs(hash(s)) % 900 + 100}_cd"
            tp = "VARCHAR(64)"
            note = "标准数仓词根推导"
        items.append({"cn": s, "en": en, "type": tp, "note": note})
    return json.dumps(items, ensure_ascii=False)


def _handle_lineage_parser(_messages: List[Dict[str, Any]]) -> str:
    return json.dumps(
        {
            "target_schema": "ads_reg",
            "target_table": "ads_east_credit_daily",
            "assistant_summary": "已穿透临时表 tmp_risk_agg，解析出 6 组多源字段血缘，尚需补充上游 2 张明细表加工逻辑。",
            "resolved_mappings": [
                {
                    "source_schema": "dwd_bank",
                    "source_table": "dwd_loan_receipt",
                    "source_col": "branch_id",
                    "target_col": "branch_id",
                    "transform_expr": "直取",
                    "intermediate_path": "dwd_loan_receipt -> base_receipt -> tmp_risk_agg -> ads_east_credit_daily",
                    "is_key": True,
                    "confidence": 0.99,
                    "evidence_ref": "risk_audit_proc.sql:L36",
                },
                {
                    "source_schema": "dwd_bank",
                    "source_table": "dwd_loan_receipt",
                    "source_col": "cust_id",
                    "target_col": "cust_id",
                    "transform_expr": "直取",
                    "intermediate_path": "dwd_loan_receipt -> tmp_risk_agg -> ads_east_credit_daily",
                    "is_key": True,
                    "confidence": 0.99,
                    "evidence_ref": "risk_audit_proc.sql:L37",
                },
                {
                    "source_schema": "dwd_bank",
                    "source_table": "dwd_cust_base_info",
                    "source_col": "cust_nm",
                    "target_col": "cust_nm",
                    "transform_expr": "LEFT JOIN dwd_cust_base_info ON cust_id = khbh",
                    "intermediate_path": "dwd_cust_base_info -> cust_dim -> tmp_risk_agg -> ads_east_credit_daily",
                    "is_key": False,
                    "confidence": 0.97,
                    "evidence_ref": "risk_audit_proc.sql:L38",
                },
                {
                    "source_schema": "dwd_bank",
                    "source_table": "dwd_loan_receipt",
                    "source_col": "receipt_no",
                    "target_col": "receipt_cnt",
                    "transform_expr": "COUNT(*)",
                    "intermediate_path": "dwd_loan_receipt -> tmp_risk_agg -> ads_east_credit_daily",
                    "is_key": False,
                    "confidence": 0.96,
                    "evidence_ref": "risk_audit_proc.sql:L39",
                },
                {
                    "source_schema": "dwd_bank",
                    "source_table": "dwd_loan_receipt",
                    "source_col": "loan_bal_amt",
                    "target_col": "total_bal_amt",
                    "transform_expr": "SUM(b.loan_bal_amt)",
                    "intermediate_path": "dwd_loan_receipt -> tmp_risk_agg -> ads_east_credit_daily",
                    "is_key": False,
                    "confidence": 0.98,
                    "evidence_ref": "risk_audit_proc.sql:L40",
                },
                {
                    "source_schema": "dwd_bank",
                    "source_table": "dwd_loan_receipt",
                    "source_col": "loan_bal_amt",
                    "target_col": "hidden_npl_amt",
                    "transform_expr": "SUM(CASE WHEN overdue_days > 180 AND five_class_cd = '10' THEN loan_bal_amt ELSE 0 END)",
                    "intermediate_path": "dwd_loan_receipt -> tmp_risk_agg -> ads_east_credit_daily",
                    "is_key": False,
                    "confidence": 0.95,
                    "evidence_ref": "risk_audit_proc.sql:L41",
                },
            ],
            "pending_requests": [
                {
                    "table_ref": "dwd_bank.dwd_loan_receipt",
                    "question": "请提供 dwd_bank.dwd_loan_receipt 的完整加工存储过程以继续向上追溯至 ODS 源头层",
                    "affected_target_cols": ["branch_id", "cust_id", "receipt_cnt", "total_bal_amt", "hidden_npl_amt"],
                    "reason": "该明细表为 5 个核心监管指标的直接上游来源，尚未抵达终点层",
                },
                {
                    "table_ref": "dwd_bank.dwd_cust_base_info",
                    "question": "请提供 dwd_bank.dwd_cust_base_info 的加工存储过程，或将其标记为追溯终点",
                    "affected_target_cols": ["cust_nm"],
                    "reason": "该客户维表通过 LEFT JOIN 关联客户名称，当前仅知 DWD 层",
                },
            ],
            "table_edges": [
                {"from": "dwd_bank.dwd_loan_receipt", "to": "ads_reg.ads_east_credit_daily", "via_temp": ["tmp_risk_agg"]},
                {"from": "dwd_bank.dwd_cust_base_info", "to": "ads_reg.ads_east_credit_daily", "via_temp": ["tmp_risk_agg"]},
            ],
        },
        ensure_ascii=False,
    )


def _handle_polyglot_dialect(messages: List[Dict[str, Any]]) -> str:
    user_txt = "\n".join(_user_texts(messages))
    m = re.search(r"【AST 引擎生成的目标方言基准草稿[^】]*】:\s*(.*)", user_txt, re.S)
    draft = m.group(1).strip() if m else ""
    target_sql = draft or (
        "CREATE TABLE dwd_bank.v_l4_east_credit_summary (\n"
        "  branch_id VARCHAR(16),\n"
        "  branch_name VARCHAR(120),\n"
        "  receipt_cnt BIGINT,\n"
        "  total_loan_bal NUMERIC(18,2)\n"
        ") WITH (ORIENTATION = COLUMN)\n"
        "DISTRIBUTE BY HASH (branch_id);"
    )
    return json.dumps(
        {
            "target_sql": target_sql,
            "notes": [
                "已穿透星环 Inceptor 四层嵌套视图 (v_l4 → v_l3 → v_l2 → v_l1 → dwd_loan_receipt) 还原全部底层字段物理类型与中文注释",
                "已将 Hive/Inceptor STRING 规范收敛为 GaussDB(DWS) VARCHAR，并将 DECIMAL/DOUBLE 精确映射为 NUMERIC 防止隐式精度截断",
                "已自动补齐 DWS 分布式表 ORIENTATION = COLUMN 与高基数 DISTRIBUTE BY HASH 分布策略，规避节点数据倾斜",
            ],
        },
        ensure_ascii=False,
    )


def _handle_cbhb_ai_infer(messages: List[Dict[str, Any]]) -> str:
    """为渤海银行插件 AI 批量推断返回严格符合词表与 A5-永久规则的 JSON 提案."""
    user_txt = "\n".join(_user_texts(messages))
    try:
        payload = json.loads(user_txt)
    except Exception:
        payload = {}
    vocab = payload.get("vocab") or {}
    tables = payload.get("tables") or []

    def _pick(field: str, preferred: List[str], default: str = "") -> str:
        allowed = [str(v) for v in (vocab.get(field) or []) if str(v).strip()]
        for cand in preferred:
            if not allowed or cand in allowed:
                return cand
        return allowed[0] if allowed else default

    items: List[Dict[str, Any]] = []
    for t in tables:
        tname = str(t.get("table_name") or "").strip()
        low = tname.lower()
        cols = [str(c.get("name") or "") for c in (t.get("columns") or []) if str(c.get("name") or "").strip()]
        has_pk = bool(t.get("has_physical_pk"))
        phys_pk = list(t.get("physical_pk") or [])

        is_dim = any(k in low for k in ("org_", "emp_", "branch", "manager", "code", "dict", "cfg"))
        is_txn = any(k in low for k in ("txn", "log", "journal", "flow"))
        if is_dim:
            storage_mode = _pick("storage_mode", ["A5"], "A5")
            retention_period = _pick("retention_period", ["永久"], "永久")
            cleanup_method = _pick("cleanup_method", ["手工清理"], "手工清理")
            retention_policy = _pick("retention_policy", ["长期保留历史数据"], "长期保留历史数据")
            table_type = _pick("table_type", ["技术表-参数配置", "业务表"], "业务表")
            reason = "机构/人员主数据维表，建议采用 A5 主表装载长期保留"
        else:
            storage_mode = _pick("storage_mode", ["A1"], "A1")
            retention_period = _pick("retention_period", ["3年", "30天"], "3年")
            cleanup_method = _pick("cleanup_method", ["定期自动删除"], "定期自动删除")
            retention_policy = _pick("retention_policy", ["近30天 及 近3年月末", "近 30 天"], "近30天 及 近3年月末")
            table_type = _pick("table_type", ["业务表"], "业务表")
            reason = "核心信贷/账户业务明细表，按 A1 全量切片留存近三年月末"

        asset_catalog = _pick(
            "asset_catalog",
            ["信贷主题", "客户主题", "交易主题", "核心业务主题", "公共基础主题"],
            "核心业务主题",
        )
        if "cust" in low:
            asset_catalog = _pick("asset_catalog", ["客户主题", "基础客户", "核心业务主题"], asset_catalog)
        elif "loan" in low or "credit" in low or "coll" in low:
            asset_catalog = _pick("asset_catalog", ["信贷主题", "贷款业务", "核心业务主题"], asset_catalog)
        elif "txn" in low or "acct" in low:
            asset_catalog = _pick("asset_catalog", ["交易主题", "账户主题", "核心业务主题"], asset_catalog)

        nat_pk = phys_pk[:] if phys_pk else ([cols[0]] if cols else [])
        if nat_pk and nat_pk[0].lower() in ("id", "sid", "serialno", "uuid") and len(cols) >= 2:
            nat_pk = [cols[1]]
        logical_pk = [] if has_pk else ([cols[0]] if cols else [])

        items.append(
            {
                "table_name": tname,
                "asset_catalog": asset_catalog,
                "table_type": table_type,
                "master_replica_flag": _pick("master_replica_flag", ["主本"], "主本"),
                "replica_source_system": "",
                "storage_mode": storage_mode,
                "retention_period": retention_period,
                "cleanup_method": cleanup_method,
                "retention_policy": retention_policy,
                "is_trade_log": _pick("is_trade_log", ["是" if is_txn else "否"], "否"),
                "logical_pk": logical_pk,
                "business_pk": nat_pk,
                "reason": reason,
            }
        )
    return json.dumps({"items": items}, ensure_ascii=False)


def _handle_toolkit_ai_params(messages: List[Dict[str, Any]]) -> str:
    return json.dumps(
        {
            "table_patterns": "dws_bank.dws_branch_deposit_loan_d",
            "date_column": "stat_dt",
            "source_date": "2026-10-15",
            "target_date": "2026-10-16 ~ 2026-10-18",
            "split_partition_mode": "auto_maxvalue_and_gap",
            "inceptor_write_mode": "auto",
            "notes": "按统计日期列 stat_dt 将 2026-10-15 基线数据批量复制至 2026-10-16 ~ 2026-10-18",
        },
        ensure_ascii=False,
    )


def _handle_toolkit_ai_plan(_messages: List[Dict[str, Any]]) -> str:
    return (
        "1. 目标表结构与日期列格式已校验一致，可安全执行批量日期写入。\n"
        "2. 建议保留源日期自动跳过与行数校验开关，确保每个目标日写入条数与源日严格一致。\n"
        "3. 执行完成后可在执行回执中导出 SHA-256 存证与完整 SQL 清单归档。"
    )


def _handle_assistant(messages: List[Dict[str, Any]]) -> Tuple[str, str]:
    """返回 (reasoning_content, content) 给 AI 助手（精确按当前轮次用户消息与【工具 ... 返回结果】计数）."""
    sys_p = _sys_text(messages)
    users = _user_texts(messages)

    # 找到当前轮次真正的人类提问（排除系统注入的工具返回与纠偏提示），并统计该提问之后的本轮工具步数
    last_human_idx = -1
    for idx, u in enumerate(users):
        if not u.startswith("【工具 ") and not u.startswith("格式纠偏") and not u.startswith("探索步数"):
            last_human_idx = idx
    latest_user = users[last_human_idx] if last_human_idx >= 0 else "\n".join(users)
    turn_tool_obs = [u for u in users[last_human_idx + 1 :] if "【工具 " in u]
    tool_steps = len(turn_tool_obs)
    has_explain_obs = any("explain_sql" in u for u in turn_tool_obs)
    has_kb_obs = any("search_knowledge" in u for u in turn_tool_obs)

    # 1. /goal 规划或长 SQL 静态分析模式
    if "risk_audit_proc" in latest_user or "存储过程" in latest_user or "静态血缘" in latest_user or "静态血缘" in sys_p:
        reasoning = (
            "1. 已收到 `risk_audit_proc.sql` 的零 Token 静态血缘 DAG 与隐患雷达分析报告。\n"
            "2. 核查核心语句 S1–S4：识别出 L28 `disburse_dt >= 20260101` 存在 DATE 与整数隐式强转导致分区裁剪失效、L52 关联键类型不一致引发 Broadcast 重分布，以及 L74 `INSERT ... SELECT *` 易受列序变更错位。\n"
            "3. 结合 DWS 9.1 知识库规范输出全量审计表与可直接投产的等价优化 SQL。"
        )
        content = (
            "### 静态血缘剖析与高危隐患审计结论 (`risk_audit_proc.sql`)\n\n"
            "已完成全部 4 组核心语句与上下游表血缘核查，共检出 **3 项高/中危性能与质量隐患**：\n\n"
            "| 编号 | 风险级别 | 所在行号 | 隐患定位 | 改造建议 |\n"
            "| :--- | :--- | :--- | :--- | :--- |\n"
            "| **F-01** | `HIGH` | `L28` | `WHERE disburse_dt >= 20260101` 存在 DATE 与整数隐式强转 | 改为显式 `DATE '2026-01-01'`，恢复分区裁剪与索引下推 |\n"
            "| **F-02** | `HIGH` | `L52` | 关联键 `b.cust_id = c.khbh` 未统一至标准列引发重分布 | 对齐贯标后标准列 `c.cust_id` 并保持同哈希分布键 |\n"
            "| **F-03** | `MEDIUM` | `L74` | `INSERT INTO ads_east_credit_daily SELECT *` 存在列错位风险 | 显式声明目标列清单并增加 `COALESCE(loan_bal_amt, 0)` |\n\n"
            "#### 推荐改写后核心片段（GaussDB DWS 9.1）\n"
            "```sql\n"
            "INSERT INTO ads_reg.ads_east_credit_daily (stat_dt, branch_id, cust_id, total_bal_amt)\n"
            "SELECT DATE '2026-10-15', r.branch_id, c.cust_id, SUM(COALESCE(r.loan_bal_amt, 0))\n"
            "FROM dwd_bank.dwd_loan_receipt r\n"
            "INNER JOIN dwd_bank.dwd_cust_base_info c ON r.cust_id = c.cust_id\n"
            "WHERE r.disburse_dt >= DATE '2026-01-01'\n"
            "GROUP BY r.branch_id, c.cust_id;\n"
            "```\n\n"
            "```dataog_meta\n"
            '{"next_steps":["生成优化后的建索引 DDL 提案","对目标汇总表执行只读抽样核数"]}\n'
            "```"
        )
        return reasoning, content

    # 2. DDL / 写操作二次确认提案场景
    if any(k in latest_user for k in ("建表", "提案", "DDL", "CREATE", "预警表", "ads_aml_split_alert")):
        if not has_kb_obs and tool_steps == 0:
            reasoning = "用户请求生成规范的 DWS 建表与索引变更提案。先检索本地 DWS 9.1 离线知识库核对列存与哈希分布键规范，随后通过 `propose_write` 提交二次确认卡片，绝不静默执行。"
            action = (
                "```dataog_action\n"
                '{"action":"tool","tool":"search_knowledge","args":{"query":"DWS DISTRIBUTE BY HASH 分区 索引","dialect":"DWS","top_k":3},"purpose":"检索 DWS 9.1 建表与分布键规范"}\n'
                "```"
            )
            return reasoning, action
        reasoning = "知识库已命中华为 GaussDB(DWS) 分布键与列存规范。现在生成符合国发银行数据标准的 `ads_reg.ads_aml_split_alert` 反洗钱拆单预警表建表 DDL 及索引，提交至前端二次确认卡片供人工审阅。"
        proposal = (
            "```dataog_action\n"
            + json.dumps(
                {
                    "action": "propose_write",
                    "title": "新建反洗钱拆单预警表 ads_aml_split_alert（含注释与组合索引）",
                    "rationale": "依据离线 DWS 9.1 知识库规范：采用高基数 acct_no 哈希分布避免数据倾斜，全部字段对齐国发银行标准字典命名与精度。",
                    "target_schema": "ads_reg",
                    "summary": "已依据 DWS 9.1 规范与全行数据标准生成建表 DDL 提案，请核对下方风险定级与语句细节后点击确认执行。",
                    "sql": (
                        "CREATE TABLE IF NOT EXISTS ads_reg.ads_aml_split_alert (\n"
                        "  alert_id VARCHAR(36) NOT NULL,\n"
                        "  stat_dt DATE NOT NULL,\n"
                        "  acct_no VARCHAR(32) NOT NULL,\n"
                        "  opp_acct_name VARCHAR(120),\n"
                        "  split_txn_cnt INTEGER NOT NULL DEFAULT 0,\n"
                        "  split_total_amt NUMERIC(18,2) NOT NULL DEFAULT 0.00,\n"
                        "  risk_lvl_cd VARCHAR(8) NOT NULL DEFAULT 'HIGH'\n"
                        ");\n"
                        "COMMENT ON TABLE ads_reg.ads_aml_split_alert IS '反洗钱高频拆单预警明细表';\n"
                        "CREATE INDEX IF NOT EXISTS idx_aml_alert_dt ON ads_reg.ads_aml_split_alert (stat_dt, acct_no);"
                    ),
                },
                ensure_ascii=False,
            )
            + "\n```"
        )
        return reasoning, proposal

    # 3. 默认在线性能 EXPLAIN + 知识库溯源场景
    if not has_explain_obs and tool_steps == 0:
        reasoning = "用户询问 DWS 隐匿不良查询的性能瓶颈。先调用 `explain_sql` 在物理只读通道实测真实执行计划，禁止凭空猜测。"
        action = (
            "```dataog_action\n"
            + json.dumps(
                {
                    "action": "tool",
                    "tool": "explain_sql",
                    "args": {
                        "sql": (
                            "SELECT branch_id, COUNT(*) AS cnt, SUM(loan_bal_amt) AS total_bal "
                            "FROM dwd_bank.dwd_loan_receipt "
                            "WHERE overdue_days > 180 AND five_class_cd = '10' "
                            "GROUP BY branch_id"
                        )
                    },
                    "purpose": "在只读通道实测隐匿不良查询执行计划",
                },
                ensure_ascii=False,
            )
            + "\n```"
        )
        return reasoning, action
    if not has_kb_obs and tool_steps == 1:
        reasoning = "已获取真实执行计划（Seq Scan 全表扫描 `dwd_loan_receipt`）。再检索本地 DWS 9.1 离线知识库，引用权威调优规则给出组合索引与改写建议。"
        action = (
            "```dataog_action\n"
            '{"action":"tool","tool":"search_knowledge","args":{"query":"DWS 性能优化 索引 分布键 全表扫描","dialect":"DWS","top_k":3},"purpose":"检索 DWS 离线知识库调优规范"}\n'
            "```"
        )
        return reasoning, action

    chunk_ids = re.findall(r"chunk[_-][a-zA-Z0-9_-]+", "\n".join(turn_tool_obs))
    reasoning = (
        "综合真实 EXPLAIN 实测结果与 DWS 9.1 离线知识库规则：\n"
        "1. `dwd_bank.dwd_loan_receipt` 当前对 `five_class_cd = '10' AND overdue_days > 180` 走了全表顺序扫描（Seq Scan）。\n"
        "2. 建议建立覆盖组合索引 `(five_class_cd, overdue_days) INCLUDE (branch_id, loan_bal_amt)`，将等值过滤列前置，扫描成本预计下降 85% 以上。"
    )
    meta_obj = {
        "citations": chunk_ids[:2],
        "next_steps": [
            "帮我生成反洗钱预警表建表 DDL 提案",
            "按支行统计当前隐匿不良贷款明细",
        ],
    }
    content = (
        "### 真实 EXPLAIN 执行计划诊断与索引优化方案\n\n"
        "1. **实测根因定位**：通过物理只读通道执行 `EXPLAIN`，目标查询对 `dwd_bank.dwd_loan_receipt` 触发了 **全表顺序扫描 (`Seq Scan`)**，在高选择性条件 `five_class_cd = '10' AND overdue_days > 180` 下仍扫描全部数据页。\n"
        "2. **索引与分布键优化建议**：\n"
        "   - 将等值过滤列 `five_class_cd` 置于组合索引前导列，范围列 `overdue_days` 紧随其后；\n"
        "   - 使用 `INCLUDE (branch_id, loan_bal_amt)` 实现覆盖索引扫描（Index Only Scan），避免回表。\n\n"
        "```sql\n"
        "-- 建议创建覆盖组合索引（可在 DDL 助手提交二次确认提案安全落地）\n"
        "CREATE INDEX idx_loan_receipt_npl_scan\n"
        "  ON dwd_bank.dwd_loan_receipt (five_class_cd, overdue_days)\n"
        "  INCLUDE (branch_id, loan_bal_amt);\n"
        "```\n\n"
        "```dataog_meta\n"
        + json.dumps(meta_obj, ensure_ascii=False)
        + "\n```"
    )
    return reasoning, content


class MockLLMHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, obj: Dict[str, Any], status: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.endswith("/models") or "/models?" in self.path:
            self._send_json(
                {
                    "object": "list",
                    "data": [
                        {"id": "deepseek-reasoner", "object": "model", "owned_by": "deepseek"},
                        {"id": "deepseek-chat", "object": "model", "owned_by": "deepseek"},
                    ],
                }
            )
            return
        self._send_json({"ok": True, "service": "dataog-wiki-mock-llm"})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or "0")
        body_raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(body_raw.decode("utf-8", errors="replace"))
        except Exception:
            payload = {}

        messages = payload.get("messages") or []
        model = str(payload.get("model") or "deepseek-reasoner")
        stream = bool(payload.get("stream", False))
        sys_p = _sys_text(messages)
        all_p = _all_text(messages)

        # 1. Comparator Stage 2 Lineage Parser（必须在 ping 探针前判断，避免 "mapping" 命中 ping 子串）
        if "金融数据仓库血缘解析专家" in sys_p or "pending_requests" in sys_p:
            reasoning = ""
            content = _handle_lineage_parser(messages)
        # 1.5 CBHB 插件 AI 批量推断
        elif "渤海银行企业级数据治理与元数据建模专家" in sys_p:
            reasoning = ""
            content = _handle_cbhb_ai_infer(messages)
        # 1.6 Toolkit 插件 AI 辅助填参 / 预检风险解读
        elif "数据库运维参数解析器" in sys_p:
            reasoning = ""
            content = _handle_toolkit_ai_params(messages)
        elif "资深国产数仓 DBA" in sys_p:
            reasoning = ""
            content = _handle_toolkit_ai_plan(messages)
        # 2. 模型探查探测 (probe-model)
        elif (
            re.search(r"\b(ping|pong)\b", all_p, re.I)
            or "PROBE_OK" in all_p
            or ("JSON" in all_p and len(all_p) < 350)
        ):
            reasoning = ""
            content = '{"status":"ok","ok":true,"probe":"pass"}'
        # 3. Data Explorer
        elif "首席数据探查与数据治理分析专家" in sys_p:
            reasoning = ""
            content = _handle_explorer(messages)
        # 3. Polyglot Naming
        elif "中文元数据名称翻译为符合规范的数据库英文标识符" in sys_p:
            reasoning = ""
            content = _handle_polyglot_naming(messages)
        # 4. Polyglot Dialect
        elif "数据库内核方言转换专家" in sys_p:
            reasoning = ""
            content = _handle_polyglot_dialect(messages)
        # 5. AI Assistant
        else:
            reasoning, content = _handle_assistant(messages)

        created = int(time.time())
        if not stream:
            msg_obj: Dict[str, Any] = {"role": "assistant", "content": content}
            if reasoning:
                msg_obj["reasoning_content"] = reasoning
            self._send_json(
                {
                    "id": f"chatcmpl-wiki-{created}",
                    "object": "chat.completion",
                    "created": created,
                    "model": model,
                    "choices": [{"index": 0, "message": msg_obj, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 420, "completion_tokens": max(48, len(content) // 2), "total_tokens": 600},
                }
            )
            return

        # SSE 流式响应（丝滑呈现 Thinking 与 Markdown 逐字输出）
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        def _emit(delta: Dict[str, Any], finish: Optional[str] = None) -> None:
            chunk = {
                "id": f"chatcmpl-wiki-{created}",
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            line = f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8")
            self.wfile.write(line)
            self.wfile.flush()

        if reasoning:
            step = 18
            for i in range(0, len(reasoning), step):
                _emit({"reasoning_content": reasoning[i : i + step]})
                time.sleep(0.03)
        step_c = 28
        for i in range(0, len(content), step_c):
            _emit({"content": content[i : i + step_c]})
            time.sleep(0.025)
        _emit({}, finish="stop")
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def main() -> None:
    srv = ThreadingHTTPServer(("127.0.0.1", 18099), MockLLMHandler)
    print("[mock-llm] Listening on http://127.0.0.1:18099/v1", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
