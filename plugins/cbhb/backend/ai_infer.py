"""批量 AI 推断引擎（仅生成前后对比提案，绝不直接落库；严禁猜测外键） (ai_infer.py)."""

from __future__ import annotations

import json
import re
from typing import Any, Callable, Dict, List, Optional, Set

from .constants import (
    STORAGE_MODE_DEFINITIONS,
    check_storage_retention_violation,
    normalize_vocab_value,
)

_AI_GOV_FIELDS = (
    "asset_catalog",
    "table_type",
    "master_replica_flag",
    "replica_source_system",
    "storage_mode",
    "retention_period",
    "cleanup_method",
    "retention_policy",
    "is_trade_log",
)

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


def _extract_json_payload(raw_text: str) -> Any:
    text = str(raw_text or "").strip()
    if not text:
        raise ValueError("大模型返回内容为空")
    m = _JSON_BLOCK_RE.search(text)
    if m:
        text = m.group(1).strip()
    try:
        return json.loads(text)
    except Exception:
        # 尝试截取最外层 JSON 数组或对象
        start_arr = text.find("[")
        end_arr = text.rfind("]")
        if start_arr != -1 and end_arr > start_arr:
            try:
                return json.loads(text[start_arr : end_arr + 1])
            except Exception:
                pass
        start_obj = text.find("{")
        end_obj = text.rfind("}")
        if start_obj != -1 and end_obj > start_obj:
            return json.loads(text[start_obj : end_obj + 1])
        raise ValueError(f"无法解析大模型返回的 JSON 结构: {text[:180]}")


def _build_batch_prompt(
    batch_tables: List[Dict[str, Any]],
    vocab: Dict[str, List[str]],
    targets: Set[str],
    schema_settings: Dict[str, Any],
) -> List[Dict[str, str]]:
    want_gov = "governance" in targets
    want_lpk = "logical_pk" in targets
    want_bpk = "business_pk" in targets

    vocab_block = {
        k: vocab.get(k, [])
        for k in (
            "asset_catalog",
            "table_type",
            "master_replica_flag",
            "replica_source_system",
            "storage_mode",
            "retention_period",
            "cleanup_method",
            "retention_policy",
            "is_trade_log",
        )
    }

    tables_brief = []
    for t in batch_tables:
        cols_summary = []
        for c in (t.get("columns") or [])[:60]:
            cols_summary.append(
                {
                    "name": c.get("column_name", ""),
                    "type": c.get("data_type", ""),
                    "comment": c.get("column_comment", "") or c.get("col_cn_name", ""),
                    "not_null": bool(c.get("is_not_null")),
                    "physical_pk": bool(c.get("is_physical_pk")),
                    "std_code": c.get("std_code", ""),
                }
            )
        tables_brief.append(
            {
                "table_name": t["table_name"],
                "table_comment": t.get("table_comment", ""),
                "has_physical_pk": bool(t.get("physical_pk")),
                "physical_pk": t.get("physical_pk") or [],
                "columns": cols_summary,
            }
        )

    sys_prompt = (
        "你是渤海银行企业级数据治理与元数据建模专家。请根据输入的库表元数据和严格的候选词表，"
        "批量推断每张表的治理元数据与主键配置。\n"
        "严格要求：\n"
        "1. 严禁猜测或输出任何外键/表间关系。\n"
        "2. 所有治理属性字段必须严格从给定词表 vocab 中选择完全一致的字符串；若某字段不适用（例如主本表的 replica_source_system），输出空字符串 \"\"。\n"
        "3. 遵循银行业务联动规律：\n"
        "   - 数据存储方式定义：A1=全量切片、A2=增量切片、A3=全量拉链、A4=增量拉链、A5=主表装载。\n"
        "   - 硬性约束：仅 A5（主表装载）允许将 retention_period 设为「永久」；A1/A2/A3/A4 严禁将 retention_period 设为「永久」，必须根据实际保留策略选择「3年」「30天」或「1天」。\n"
        "   - 系统框架/配置/菜单/权限/流程类表（如 a3bs_*, awe_*, wf_*, code_library 等）及永久留存的业务主表多为「A5」「永久」「手工清理」「长期保留历史数据」（其中配置类多为「技术表-参数配置」「主本」）。\n"
        "   - 运行日志/错误日志/审计记录表多为「技术表-操作记录」。\n"
        "   - 外部集市同步/快照副本表（如 rdam_api_*, *_rd_s, *_md_s, yq_* 等含 dw_snsh_dt/dw_srcsys_cd）多为「冗余表」「副本」「风险领域集市」「A1」（全量切片）「定期自动删除」及有限存储期限（近 30 天->30天 / 近30天 及 近3年月末->3年 / 仅保留跑批当天->1天）。\n"
        "   - 业务核心明细/预警结果/客户名单表（如 dp_*, rdam_biz_* 等）多为「业务表」「主本」。\n"
        "   - 代理键（如 serialno, sid, id, uuid）作为物理主键时，业务主键 (business_pk) 应识别真正的自然业务唯一组合列（如 data_dt + cust_no / cardtype + roleid 等）；若物理主键本身已是自然业务键，则 business_pk 与物理主键一致。\n"
        "   - logical_pk 仅在 has_physical_pk=false 时推断；若已有物理主键请返回空数组 []。\n"
        "   - logical_pk 和 business_pk 只能使用该表真实存在的 column name。\n"
        "4. 仅返回严格合法的 JSON 对象，格式为：{\"items\": [{\"table_name\": \"...\", ...}]}，不要输出任何额外解释文本。"
    )

    schema_hint = {
        "infer_targets": {
            "governance": want_gov,
            "logical_pk": want_lpk,
            "business_pk": want_bpk,
        },
        "schema_defaults": {
            "storage_mode": schema_settings.get("default_storage_mode") or "A1",
        },
        "storage_mode_definitions": STORAGE_MODE_DEFINITIONS,
        "storage_retention_rule": "仅 A5（主表装载）允许将 retention_period 设为「永久」，A1/A2/A3/A4 严禁使用「永久」",
        "vocab": vocab_block,
        "output_item_schema": {
            "table_name": "string (原表名)",
            "asset_catalog": "string (来自 vocab.asset_catalog)" if want_gov else "(省略)",
            "table_type": "string (来自 vocab.table_type)" if want_gov else "(省略)",
            "master_replica_flag": "string (来自 vocab.master_replica_flag)" if want_gov else "(省略)",
            "replica_source_system": "string (副本时来自 vocab.replica_source_system，主本为空)" if want_gov else "(省略)",
            "storage_mode": "string (来自 vocab.storage_mode)" if want_gov else "(省略)",
            "retention_period": "string (来自 vocab.retention_period)" if want_gov else "(省略)",
            "cleanup_method": "string (来自 vocab.cleanup_method)" if want_gov else "(省略)",
            "retention_policy": "string (来自 vocab.retention_policy)" if want_gov else "(省略)",
            "is_trade_log": "string (来自 vocab.is_trade_log)" if want_gov else "(省略)",
            "logical_pk": ["string (仅无物理主键表)"] if want_lpk else "(省略)",
            "business_pk": ["string (自然业务主键列名)"] if want_bpk else "(省略)",
            "reason": "string (简短中文推断依据，不超过40字)",
        },
        "tables": tables_brief,
    }

    return [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": json.dumps(schema_hint, ensure_ascii=False)},
    ]


def _validate_and_diff_item(
    raw_item: Dict[str, Any],
    table_info: Dict[str, Any],
    vocab: Dict[str, List[str]],
    targets: Set[str],
) -> Dict[str, Any]:
    tname = table_info["table_name"]
    current_cfg = table_info.get("current_config") or {}
    phys_pk = list(table_info.get("physical_pk") or [])
    valid_cols = {str(c.get("column_name") or "").lower(): str(c.get("column_name") or "") for c in (table_info.get("columns") or [])}

    suggested: Dict[str, Any] = {}
    warnings: List[str] = []

    if "governance" in targets:
        for field in _AI_GOV_FIELDS:
            raw_val = str(raw_item.get(field) or "").strip()
            if not raw_val:
                continue
            norm_val = normalize_vocab_value(field, raw_val)
            allowed = vocab.get(field) or []
            if allowed and norm_val not in allowed:
                # 宽松去空格匹配一次
                matched = next((a for a in allowed if a.replace(" ", "") == norm_val.replace(" ", "")), "")
                if matched:
                    suggested[field] = matched
                else:
                    warnings.append(f"{field} 值 '{raw_val}' 不在有效词表中，已忽略")
            else:
                suggested[field] = norm_val
        # 主本表清空副本来源系统
        if suggested.get("master_replica_flag") == "主本":
            suggested["replica_source_system"] = ""

        # 硬性规则纠偏：仅 A5（主表装载）可使用「永久」保存策略
        eff_mode = str(suggested.get("storage_mode") or current_cfg.get("storage_mode") or "").strip()
        eff_period = str(suggested.get("retention_period") or "").strip()
        eff_policy = str(suggested.get("retention_policy") or "").strip()
        if eff_period == "永久" or "永久" in eff_policy:
            if check_storage_retention_violation(eff_mode, eff_period or "永久", eff_policy):
                if suggested.get("storage_mode") in ("A1", "A2", "A3", "A4") and eff_policy in (
                    "仅保留跑批当天",
                    "近 30 天",
                    "近30天 及 近3年月末",
                ):
                    policy_to_period = {
                        "仅保留跑批当天": "1天",
                        "近 30 天": "30天",
                        "近30天 及 近3年月末": "3年",
                    }
                    suggested["retention_period"] = policy_to_period[eff_policy]
                    warnings.append("非 A5 存储方式不可使用「永久」，已按保留策略自动调整存储期限")
                else:
                    suggested["storage_mode"] = "A5"
                    warnings.append("仅 A5（主表装载）可使用「永久」保存策略，已自动将存储方式调整为 A5")
        elif (
            suggested.get("storage_mode") in ("A1", "A2", "A3", "A4")
            and "retention_period" not in suggested
            and str(current_cfg.get("retention_period") or "").strip() == "永久"
        ):
            warnings.append("该表当前存储期限为「永久」，与非 A5 存储方式冲突，请同步调整存储期限")

    if "logical_pk" in targets and not phys_pk:
        raw_lpk = raw_item.get("logical_pk")
        if isinstance(raw_lpk, list):
            cleaned_lpk: List[str] = []
            for col in raw_lpk:
                ck = str(col or "").strip().lower()
                if ck in valid_cols:
                    if valid_cols[ck] not in cleaned_lpk:
                        cleaned_lpk.append(valid_cols[ck])
                elif ck:
                    warnings.append(f"逻辑主键列 '{col}' 不存在，已忽略")
            if cleaned_lpk:
                suggested["logical_pk"] = cleaned_lpk

    if "business_pk" in targets:
        raw_bpk = raw_item.get("business_pk")
        if isinstance(raw_bpk, list):
            cleaned_bpk: List[str] = []
            for col in raw_bpk:
                ck = str(col or "").strip().lower()
                if ck in valid_cols:
                    if valid_cols[ck] not in cleaned_bpk:
                        cleaned_bpk.append(valid_cols[ck])
                elif ck:
                    warnings.append(f"业务主键列 '{col}' 不存在，已忽略")
            if cleaned_bpk:
                suggested["business_pk"] = cleaned_bpk

    # 计算前后差异
    current_view: Dict[str, Any] = {}
    changed_fields: List[str] = []
    empty_fill_fields: List[str] = []
    for k, sval in suggested.items():
        cval = current_cfg.get(k)
        current_view[k] = cval
        if isinstance(sval, list):
            c_norm = [str(x).lower() for x in (cval or [])]
            s_norm = [str(x).lower() for x in sval]
            if c_norm != s_norm:
                changed_fields.append(k)
            if not c_norm and s_norm:
                empty_fill_fields.append(k)
        else:
            c_str = str(cval or "").strip()
            s_str = str(sval or "").strip()
            if c_str != s_str:
                changed_fields.append(k)
            if not c_str and s_str:
                empty_fill_fields.append(k)

    return {
        "table_name": tname,
        "table_comment": table_info.get("table_comment", ""),
        "has_physical_pk": bool(phys_pk),
        "physical_pk": phys_pk,
        "current": current_view,
        "suggested": suggested,
        "changed_fields": changed_fields,
        "empty_fill_fields": empty_fill_fields,
        "reason": str(raw_item.get("reason") or "").strip(),
        "warnings": warnings,
    }


def infer_tables_preview(
    ctx: Any,
    *,
    tables_payload: List[Dict[str, Any]],
    vocab: Dict[str, List[str]],
    schema_settings: Dict[str, Any],
    targets: List[str],
    provider_id: str = "",
    model: str = "",
    batch_size: int = 12,
    progress_cb: Optional[Callable[..., None]] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """分批调用底座 LLMHub 推断表治理属性与主/业务主键，仅返回对比预览，绝不写库."""
    valid_targets = {t for t in (targets or []) if t in ("governance", "logical_pk", "business_pk")}
    if not valid_targets:
        raise ValueError("请至少选择一个推断目标（治理属性 / 逻辑主键 / 业务主键）")
    if not tables_payload:
        raise ValueError("没有可用于 AI 推断的目标表")

    by_name = {str(t["table_name"]).lower(): t for t in tables_payload}
    proposals: List[Dict[str, Any]] = []
    batch_warnings: List[str] = []
    total = len(tables_payload)
    eff_batch = max(1, min(int(batch_size or 12), 30))
    total_batches = (total + eff_batch - 1) // eff_batch
    used_model = model
    used_provider = provider_id

    for b_idx in range(total_batches):
        if cancel_check and cancel_check():
            batch_warnings.append("用户已取消后续批次推断，已保留已完成批次的预览结果")
            break
        chunk = tables_payload[b_idx * eff_batch : (b_idx + 1) * eff_batch]
        if progress_cb:
            pct = 10 + int(80 * b_idx / max(1, total_batches))
            progress_cb(
                pct,
                "AI 批量推断",
                f"正在推断第 {b_idx + 1}/{total_batches} 批（共 {len(chunk)} 张表）...",
                b_idx * eff_batch,
                total,
            )

        messages = _build_batch_prompt(chunk, vocab, valid_targets, schema_settings)
        call_kwargs: Dict[str, Any] = {
            "messages": messages,
            "provider_id": provider_id,
            "model": model,
            "temperature": 0.1,
            "timeout_sec": 90.0,
        }
        if cancel_check is not None:
            call_kwargs["cancel_check"] = cancel_check

        try:
            resp = ctx.llm_hub.chat_completion(**call_kwargs)
        except TypeError:
            # 兼容 dev_host 极简 stub 签名
            resp = ctx.llm_hub.chat_completion(messages=messages, provider_id=provider_id, model=model)

        if isinstance(resp, dict):
            raw_content = str(resp.get("content") or resp.get("text") or "")
            if not used_model and resp.get("model"):
                used_model = str(resp["model"])
            if not used_provider and resp.get("provider_id"):
                used_provider = str(resp["provider_id"])
        else:
            raw_content = str(resp or "")

        parsed = _extract_json_payload(raw_content)
        raw_items = parsed.get("items") if isinstance(parsed, dict) else parsed
        if not isinstance(raw_items, list):
            raise ValueError("大模型返回 JSON 缺少 items 列表")

        seen_in_batch: Set[str] = set()
        for raw_item in raw_items:
            if not isinstance(raw_item, dict):
                continue
            tkey = str(raw_item.get("table_name") or "").strip().lower()
            if not tkey or tkey not in by_name or tkey in seen_in_batch:
                continue
            seen_in_batch.add(tkey)
            proposals.append(
                _validate_and_diff_item(raw_item, by_name[tkey], vocab, valid_targets)
            )

    if progress_cb:
        progress_cb(95, "整理对比提案", f"已生成 {len(proposals)} 张表的对比预览", len(proposals), total)

    return {
        "ok": True,
        "provider_id": used_provider,
        "model": used_model,
        "targets": sorted(valid_targets),
        "total_requested": total,
        "proposal_count": len(proposals),
        "proposals": proposals,
        "warnings": batch_warnings,
    }
