"""轻量级 AI 智能辅助引擎 — 专为 DeepSeek V4 flash 等低延迟/低版本模型优化 (ai_assistant.py).

设计红线：
1. AI 绝不直接生成并执行破坏性变更 SQL —— 实际变更 SQL 100% 由确定性 DialectAdapter 生成；
2. 提示词极简紧凑（< 1500 tokens）、低温 (0.1)、强 JSON Schema 约束，充分适配轻量 Flash 模型；
3. 自动剥离 `<think>...</think>` 思考标签；当系统未配置大模型或调用失败时，优雅降级为本地确定性规则引擎。
"""

from __future__ import annotations

import datetime
import json
import re
from typing import Any, Dict, List, Optional, Tuple

_THINK_TAG_RE = re.compile(r"<think>[\s\S]*?</think>", re.IGNORECASE)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)


_VALID_SPLIT_MODES = frozenset({"auto_maxvalue_and_gap", "maxvalue_only", "always_split", "disabled"})
_VALID_INCEPTOR_MODES = frozenset({"auto", "insert_overwrite", "acid_dml"})
_VALID_SAMPLE_MODES = frozenset({"all", "limit", "percent"})
_INCEPTOR_DB_TYPES = frozenset({"INCEPTOR", "ARGODB", "TRANSWARP_INCEPTOR", "TDH", "HOLODESK", "HIVE"})
_CRUD_DYN_CODE_RE = re.compile(r"\b113(?:3[5-9]|[4-8]\d|9[0-7])\b")
_TABLE_TOKEN_RE = re.compile(
    r"(?<![a-zA-Z0-9_])("
    r"[a-zA-Z_][a-zA-Z0-9_]*\.[a-zA-Z0-9_%*]+"
    r"|[a-zA-Z_][a-zA-Z0-9_]*[%*][a-zA-Z0-9_%*]*"
    r")(?![a-zA-Z0-9_%*])"
)


def _strip_think(text: str) -> str:
    return _THINK_TAG_RE.sub("", str(text or "")).strip()


def _extract_json_obj(raw_text: str) -> Optional[Dict[str, Any]]:
    clean = _strip_think(raw_text)
    if not clean:
        return None
    m = _JSON_FENCE_RE.search(clean)
    cand = m.group(1).strip() if m else clean
    try:
        parsed = json.loads(cand)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        pass
    # 回退抓取最外层花括号
    l_idx = clean.find("{")
    r_idx = clean.rfind("}")
    if l_idx >= 0 and r_idx > l_idx:
        try:
            parsed = json.loads(clean[l_idx : r_idx + 1])
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None
    return None


class ToolkitAIAssistant:
    """面向便利工具箱的结构化 AI 辅助器."""

    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx

    def _call_llm(
        self,
        messages: List[Dict[str, str]],
        *,
        max_tokens: int = 700,
        temperature: float = 0.1,
    ) -> Tuple[bool, str, str]:
        """调用平台统一 LLMHub；返回 (used_llm, content, model_name)."""
        llm_hub = getattr(self.ctx, "llm_hub", None)
        if llm_hub is None:
            return (False, "", "")
        try:
            models = llm_hub.list_available_models() or []
            if not models:
                return (False, "", "")
            resp = llm_hub.chat_completion(
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout_sec=30.0,
            )
            content = _strip_think(str((resp or {}).get("content") or ""))
            model_name = str((resp or {}).get("model") or "")
            # 识别 dev_host 离线 mock 模型，仍如实标注但允许规则兜底补充
            if not content:
                return (False, "", model_name)
            return (True, content, model_name)
        except Exception:
            return (False, "", "")

    def _resolve_connection_db_type(self, connection_id: str) -> str:
        cid = str(connection_id or "").strip()
        if not cid:
            return ""
        hub = getattr(self.ctx, "connection_hub", None)
        if hub is None:
            return ""
        try:
            prof = hub.require_profile(cid)
            return str(getattr(prof, "db_type", "") or "").strip().upper()
        except Exception:
            return ""

    def assist_copy_date_params(
        self,
        *,
        instruction: str,
        connection_id: str = "",
        catalog_tables: Optional[List[str]] = None,
        db_type: str = "",
    ) -> Dict[str, Any]:
        """从自然语言指令中提取批量日期复制表单参数（仅回填表单，绝不自动执行）."""
        text = str(instruction or "").strip()
        if not text:
            raise ValueError("请输入自然语言需求描述")

        eff_db_type = str(db_type or "").strip().upper() or self._resolve_connection_db_type(connection_id)
        is_inceptor = eff_db_type in _INCEPTOR_DB_TYPES

        today_str = datetime.date.today().isoformat()
        sample_tables = (catalog_tables or [])[:40]
        if is_inceptor:
            sys_prompt = (
                "你是星环 Inceptor / ArgoDB 数仓运维参数解析器。请严格只输出一个 JSON 对象，不要输出任何额外文字。\n"
                f"今天日期: {today_str}。\n"
                "JSON 字段定义:\n"
                '{"table_patterns": "逗号分隔表名或通配规则如 ods.fact_%", '
                '"date_column": "日期字段名", '
                '"source_date": "YYYY-MM-DD", '
                '"target_date": "YYYY-MM-DD 或 YYYY-MM-DD ~ YYYY-MM-DD", '
                '"inceptor_write_mode": "auto 或 insert_overwrite 或 acid_dml", '
                '"inceptor_txn_type": "可选如 inceptor 或 holodesk，未指定则留空", '
                '"sample_mode": "all 或 limit 或 percent", '
                '"sample_limit": 0, '
                '"sample_percent": 10, '
                '"timeout_sec": 600, '
                '"concurrency": 2, '
                '"notes": "一句话解释解析依据"}'
            )
        else:
            sys_prompt = (
                "你是数据库运维参数解析器。请严格只输出一个 JSON 对象，不要输出任何额外文字。\n"
                f"今天日期: {today_str}。\n"
                "JSON 字段定义:\n"
                '{"table_patterns": "逗号分隔表名或通配规则如 rdam.fact_%", '
                '"date_column": "日期字段名", '
                '"source_date": "YYYY-MM-DD", '
                '"target_date": "YYYY-MM-DD 或 YYYY-MM-DD ~ YYYY-MM-DD", '
                '"split_partition_mode": "auto_maxvalue_and_gap 或 disabled", '
                '"inceptor_write_mode": "auto 或 insert_overwrite 或 acid_dml", '
                '"sample_mode": "all 或 limit 或 percent", '
                '"sample_limit": 0, '
                '"sample_percent": 10, '
                '"notes": "一句话解释解析依据"}'
            )
        user_prompt = f"用户指令: {text}"
        if eff_db_type:
            user_prompt += f"\n当前数据源类型: {eff_db_type}"
        if sample_tables:
            user_prompt += f"\n当前连接部分表参考: {', '.join(sample_tables)}"

        used_llm, raw_content, model_name = self._call_llm(
            [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}],
            max_tokens=450,
            temperature=0.05,
        )
        parsed = _extract_json_obj(raw_content) if used_llm else None
        if parsed and any(parsed.get(k) for k in ("table_patterns", "date_column", "source_date", "target_date")):
            raw_split = str(parsed.get("split_partition_mode") or "auto_maxvalue_and_gap").strip().lower()
            raw_inc = str(parsed.get("inceptor_write_mode") or "auto").strip().lower()
            raw_sm = str(parsed.get("sample_mode") or "all").strip().lower()
            eff_split = raw_split if raw_split in _VALID_SPLIT_MODES else "auto_maxvalue_and_gap"
            eff_inc = raw_inc if raw_inc in _VALID_INCEPTOR_MODES else "auto"
            eff_sm = raw_sm if raw_sm in _VALID_SAMPLE_MODES else "all"
            try:
                eff_sl = max(0, min(100_000_000, int(parsed.get("sample_limit") or 0)))
            except Exception:
                eff_sl = 0
            try:
                eff_sp = round(max(0.01, min(100.0, float(parsed.get("sample_percent") or 10.0))), 2)
            except Exception:
                eff_sp = 10.0
            if eff_sm == "limit" and eff_sl < 1:
                eff_sm = "all"
            suggestion: Dict[str, Any] = {
                "table_patterns": str(parsed.get("table_patterns") or "").strip(),
                "date_column": str(parsed.get("date_column") or "").strip(),
                "source_date": str(parsed.get("source_date") or "").strip(),
                "target_date": str(parsed.get("target_date") or "").strip(),
                "split_partition_mode": eff_split,
                "inceptor_write_mode": eff_inc,
                "sample_mode": eff_sm,
                "sample_limit": eff_sl,
                "sample_percent": eff_sp,
                "notes": str(parsed.get("notes") or "由大模型从自然语言解析，请核对后执行预检").strip(),
            }
            if is_inceptor:
                raw_txn = str(parsed.get("inceptor_txn_type") or "").strip()
                if raw_txn and re.match(r"^[a-zA-Z0-9_.-]+$", raw_txn):
                    suggestion["inceptor_txn_type"] = raw_txn
                else:
                    suggestion["inceptor_txn_type"] = ""
                try:
                    t_sec = int(parsed.get("timeout_sec") or 600)
                except Exception:
                    t_sec = 600
                suggestion["timeout_sec"] = max(60, min(3600, t_sec))
                try:
                    conc = int(parsed.get("concurrency") or 2)
                except Exception:
                    conc = 2
                suggestion["concurrency"] = max(1, min(4, conc))
            return {
                "ok": True,
                "source": "llm",
                "model": model_name,
                "suggestion": suggestion,
            }

        # 本地确定性规则兜底解析（兼容无大模型或离线沙箱）
        suggestion = self._heuristic_parse_params(text, catalog_tables=sample_tables, db_type=eff_db_type)
        return {
            "ok": True,
            "source": "heuristic_fallback",
            "model": model_name or "builtin-rules",
            "suggestion": suggestion,
        }

    @staticmethod
    def _heuristic_parse_params(
        text: str,
        *,
        catalog_tables: Optional[List[str]] = None,
        db_type: str = "",
    ) -> Dict[str, Any]:
        today = datetime.date.today()
        is_inceptor = str(db_type or "").strip().upper() in _INCEPTOR_DB_TYPES
        # 1. 提取显式日期（支持 YYYY-MM-DD / YYYY/MM/DD / YYYYMMDD）
        dates = re.findall(r"(?<!\d)(\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{8})(?!\d)", text)
        norm_dates: List[str] = []
        for d in dates:
            if len(d) == 8 and d.isdigit():
                norm_dates.append(f"{d[:4]}-{d[4:6]}-{d[6:8]}")
            else:
                parts = re.split(r"[-/]", d)
                if len(parts) == 3:
                    norm_dates.append(f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}")

        # 若缺少显式日期，支持常见相对中文日期表达（前天/昨天/今天/明天）
        if len(norm_dates) < 2:
            rel_hits: List[Tuple[int, str]] = []
            for kw, offset in (("前天", -2), ("昨天", -1), ("昨日", -1), ("今天", 0), ("今日", 0), ("明天", 1), ("明日", 1)):
                for m in re.finditer(kw, text):
                    rel_hits.append((m.start(), (today + datetime.timedelta(days=offset)).isoformat()))
            rel_hits.sort(key=lambda x: x[0])
            for _, ds in rel_hits:
                if ds not in norm_dates:
                    norm_dates.append(ds)

        source_date = norm_dates[0] if len(norm_dates) >= 1 else ""
        if len(norm_dates) >= 3:
            target_date = f"{norm_dates[1]} ~ {norm_dates[2]}"
        elif len(norm_dates) == 2:
            target_date = norm_dates[1]
        else:
            target_date = ""

        # 2. 提取带 schema.table 或通配符 % / * 的表名（严防 \b 截断末尾 %/*）
        tbl_hits = [m.group(1) for m in _TABLE_TOKEN_RE.finditer(text)]
        # 若未提取到带点/通配符规则，尝试匹配当前连接目录中出现的裸表名
        if not tbl_hits and catalog_tables:
            low_text = text.lower()
            for fq in catalog_tables:
                bare = fq.split(".", 1)[-1]
                if len(bare) >= 3 and re.search(rf"(?<![a-zA-Z0-9_]){re.escape(bare.lower())}(?![a-zA-Z0-9_])", low_text):
                    tbl_hits.append(fq)

        # 3. 提取日期字段名
        col_m = re.search(
            r"(?:日期字段|日期列|时间字段|分区键|列)\s*(?:是|为|叫|:|：)?\s*([a-zA-Z_][a-zA-Z0-9_]*)",
            text,
        )
        date_col = col_m.group(1) if col_m else ""

        low_t = text.lower()
        split_mode = "disabled" if (is_inceptor or "禁用 split" in low_t or "不要split" in low_t or "关闭split" in low_t) else "auto_maxvalue_and_gap"
        inc_mode = "acid_dml" if ("acid" in low_t or "delete" in low_t) else (
            "insert_overwrite" if "overwrite" in low_t else "auto"
        )

        # 4. 提取简单抽样规则（百分比 / LIMIT 行数上限）
        sample_mode = "all"
        sample_limit = 0
        sample_percent = 10.0

        pct_m = re.search(
            r"(?:抽样|采样|随机|比例|取|复制)\s*(?:约)?\s*(\d+(?:\.\d+)?)\s*%|(\d+(?:\.\d+)?)\s*%\s*(?:抽样|采样|数据|随机)",
            text,
            re.IGNORECASE,
        )
        if pct_m:
            raw_p = float(pct_m.group(1) or pct_m.group(2))
            if 0.01 <= raw_p <= 100.0:
                sample_mode = "percent"
                sample_percent = round(raw_p, 2)

        lim_m = re.search(
            r"(?:limit\s+|限制\s*|上限\s*|封顶\s*|最多\s*|前\s*|只复制\s*|每表(?:每天)?\s*(?:最多|限|取)?\s*)(\d+(?:\.\d+)?)\s*(万|w|k|千)?\s*(?:行|条)?",
            text,
            re.IGNORECASE,
        )
        if lim_m:
            num_v = float(lim_m.group(1))
            unit = str(lim_m.group(2) or "").lower()
            mult = 10000 if unit in ("万", "w") else (1000 if unit in ("k", "千") else 1)
            lim_int = max(0, min(100_000_000, int(round(num_v * mult))))
            if lim_int >= 1:
                sample_limit = lim_int
                if sample_mode == "all":
                    sample_mode = "limit"

        out: Dict[str, Any] = {
            "table_patterns": ", ".join(dict.fromkeys(tbl_hits)),
            "date_column": date_col,
            "source_date": source_date,
            "target_date": target_date,
            "split_partition_mode": split_mode,
            "inceptor_write_mode": inc_mode,
            "sample_mode": sample_mode,
            "sample_limit": sample_limit,
            "sample_percent": sample_percent,
            "notes": (
                "已按星环 Inceptor/ArgoDB 推荐策略（超时 600s · 2 线程）从文本提取候选参数"
                if is_inceptor
                else "已由本地规则从文本中提取候选参数（未命中可用大模型或返回非 JSON，已自动兜底）"
            ),
        }
        if is_inceptor:
            txn_m = re.search(r"transaction\.type\s*=\s*([a-zA-Z0-9_.-]+)", text, re.IGNORECASE)
            out["inceptor_txn_type"] = txn_m.group(1) if txn_m else ""
            to_m = re.search(r"(?:超时|timeout)\s*(?:设为|为|=|:|：)?\s*(\d{2,4})", text, re.IGNORECASE)
            out["timeout_sec"] = max(60, min(3600, int(to_m.group(1)))) if to_m else 600
            conc_m = re.search(r"(?:并发|线程)\s*(?:设为|为|=|:|：)?\s*(\d{1,2})", text, re.IGNORECASE)
            out["concurrency"] = max(1, min(4, int(conc_m.group(1)))) if conc_m else 2
        return out

    def analyze_plan(self, plan_result: Dict[str, Any]) -> Dict[str, Any]:
        """对预检评估结果进行精简上下文风险解读与策略建议（适配 DeepSeek V4 flash）."""
        dialect = (plan_result.get("dialect") or {}).get("display_name") or plan_result.get("db_type") or ""
        tables = plan_result.get("tables") or []
        compact_rows = []
        for t in tables[:30]:
            compact_rows.append(
                {
                    "table": t.get("fq_name"),
                    "status": t.get("status"),
                    "engine": t.get("storage_engine"),
                    "date_fmt": t.get("detected_date_format"),
                    "strategy": t.get("strategy"),
                    "src_rows": t.get("source_row_count"),
                    "warnings": t.get("warnings") or [],
                    "blockers": t.get("blockers") or [],
                }
            )
        summary_blob = {
            "dialect": dialect,
            "source_date": plan_result.get("source_date"),
            "target_range": plan_result.get("target_range_display"),
            "total_days": plan_result.get("total_days"),
            "source_date_overlap": plan_result.get("source_date_overlap"),
            "counts": plan_result.get("summary"),
            "tables": compact_rows,
        }

        sys_prompt = (
            "你是资深国产数仓 DBA（精通华为 DWS ORA 模式、PostgreSQL、星环 Inceptor ORC ACID 与 ArgoDB Holodesk）。"
            "请根据给定的预检 JSON，用简洁中文给出 3~5 条可执行风险提示与调优建议（每条不超过 40 字），不要输出多余寒暄。"
        )
        used_llm, raw_content, model_name = self._call_llm(
            [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": json.dumps(summary_blob, ensure_ascii=False)},
            ],
            max_tokens=500,
            temperature=0.1,
        )

        # 同时生成确定性规则要点，确保在离线 mock LLM 下也有高价值建议
        rule_points = self._heuristic_plan_advice(plan_result)
        is_mock = "sdk mock llm" in raw_content.lower() or model_name == "sdk-mock-model"
        if used_llm and raw_content and not is_mock:
            return {
                "ok": True,
                "source": "llm",
                "model": model_name,
                "analysis": raw_content,
                "highlights": rule_points,
            }
        return {
            "ok": True,
            "source": "heuristic_fallback" if not used_llm or is_mock else "llm",
            "model": model_name or "builtin-advisor",
            "analysis": "\n".join(f"• {p}" for p in rule_points),
            "highlights": rule_points,
        }

    @staticmethod
    def _heuristic_plan_advice(plan_result: Dict[str, Any]) -> List[str]:
        pts: List[str] = []
        if plan_result.get("dialect_direction") or plan_result.get("mode") in (
            "direct_sync",
            "extract_only",
            "restore_snapshot",
        ):
            summary = plan_result.get("summary") or {}
            tables = plan_result.get("tables") or []
            rebuilds = int(summary.get("backup_rebuild") or 0)
            fks = int(summary.get("fk_count") or 0)
            blocked = int(summary.get("blocked") or 0)
            tgt_db = str(plan_result.get("target_db_type") or "").strip().upper()
            src_db = str(plan_result.get("source_db_type") or "").strip().upper()
            is_inc_ddl = tgt_db in _INCEPTOR_DB_TYPES or src_db in _INCEPTOR_DB_TYPES
            eff_conc = int(plan_result.get("effective_concurrency") or 1)

            if rebuilds > 0:
                if tgt_db in _INCEPTOR_DB_TYPES:
                    pts.append(
                        f"共有 {rebuilds} 张目标星环表已存在，将采用重命名备份为 _bak_ + 断连自愈补偿回滚；确认无误后建议在回执中一键清理 _bak_ 备份表。"
                    )
                else:
                    pts.append(f"共有 {rebuilds} 张目标表已存在，将安全重命名备份为 _bak_ 并按同名列回插数据。")
            if is_inc_ddl:
                has_holo_or_orc = any(
                    any(
                        k in (str(t.get("storage_type") or "") + " " + str(t.get("sanitized_ddl") or "")).upper()
                        for k in ("HOLODESK", "ORC")
                    )
                    for t in tables
                )
                if has_holo_or_orc:
                    pts.append("Holodesk 表已自动剥离集群绑定 TBLPROPERTIES；ORC ACID 表需确保包含 CLUSTERED BY 分桶与 transactional=true。")
                if eff_conc > 2:
                    pts.append(f"当前结构同步并发为 {eff_conc} 线程，星环集群建议控制并发 ≤ 2 线程以降低 MetaStore / Shiva 锁竞争。")
            drop_warns = [t for t in tables if any("不在新结构中" in w for w in (t.get("warnings") or []))]
            if drop_warns:
                pts.append(f"{len(drop_warns)} 张表存在原列缺失（如 {drop_warns[0].get('fq_name')}），缺失列数据仅保留在备份表中。")
            type_warns = [t for t in tables if any("类型变更" in w for w in (t.get("warnings") or []))]
            if type_warns:
                pts.append(f"{len(type_warns)} 张表存在字段类型变更，请确认历史数据可无损转换（Inceptor CAST 不兼容值将静默置 NULL）。")
            if fks > 0:
                pts.append(f"检测到 {fks} 条外键约束，将在所有表建完并回插数据后的 Pass 2 统一应用。")
            if blocked > 0:
                pts.append(f"有 {blocked} 个对象被阻断（视图或 DDL 为空），执行时将自动排除。")
            if not pts:
                pts.append("全部表结构已通过方言清洗与冲突核验，可直接发起同步。")
            return pts

        db_type_up = str(
            plan_result.get("db_type")
            or (plan_result.get("dialect") or {}).get("dialect_id")
            or ""
        ).strip().upper()
        is_inc_copy = db_type_up in _INCEPTOR_DB_TYPES
        opts = plan_result.get("options") or {}
        eff_conc = int(plan_result.get("effective_concurrency") or opts.get("concurrency") or 1)
        total_days = int(plan_result.get("total_days") or 1)

        if plan_result.get("source_date_overlap"):
            pts.append("来源基准日落入目标日期区间，已建议开启「自动跳过来源日」避免源数据被先清后写。")
        tables = plan_result.get("tables") or []
        blocked = [t for t in tables if t.get("status") == "BLOCKED"]
        if blocked:
            pts.append(
                f"共有 {len(blocked)} 张表被阻断（如 {blocked[0].get('fq_name')}），常见原因为缺失日期列、视图或非 ACID 非分区 Inceptor 表。"
            )
        if is_inc_copy:
            if eff_conc > 2:
                pts.append(f"星环 Inceptor 当前并发 {eff_conc} 线程，高并发易引发 HiveServer2/Shiva 锁竞争，建议 1~2 线程平稳执行。")
            raw_to = int(opts.get("timeout_sec") or 0)
            if raw_to and raw_to < 300:
                pts.append(f"当前单步超时为 {raw_to}s，星环大表写入建议调高至 600s 以上避免集群排队超时。")
            if total_days >= 5 and str(opts.get("verify_rowcount") or "auto").lower() not in ("off", "never"):
                pts.append(f"本次覆盖 {total_days} 天，星环默认按天执行 COUNT(1) 行数复核；超大表可在策略中按需关闭以提速。")
            engines = {str(t.get("storage_engine") or "").upper() for t in tables if t.get("storage_engine")}
            if "ORC_ACID" in engines and "HOLODESK" in engines:
                pts.append("本次同时包含 ORC ACID 与 Holodesk 表，引擎已自动隔离事务会话并在必要时切换 ACID DELETE + INSERT。")
        pk_risks = [t for t in tables if any("主键" in w or "唯一" in w for w in (t.get("warnings") or []))]
        if pk_risks:
            pts.append(f"{len(pk_risks)} 张表的主键/唯一约束不含日期列，跨日复制大概率触发主键冲突，请确认是否需剔除。")
        split_hits = [t for t in tables if "SPLIT" in str(t.get("strategy") or "")]
        if split_hits:
            pts.append(
                f"{len(split_hits)} 张 DWS 表将自动执行 SPLIT PARTITION 切分 MAXVALUE/空洞分区，若含全局索引将自动附加 UPDATE GLOBAL INDEX。"
            )
        empty_hits = [t for t in tables if int(t.get("source_row_count") or 0) == 0 and t.get("status") != "BLOCKED"]
        if empty_hits:
            pts.append(f"{len(empty_hits)} 张表在基准来源日无数据（0 行），默认将自动跳过，防止误清空目标区间。")
        sampling = plan_result.get("sampling") or {}
        if sampling.get("mode") in ("limit", "percent") and sampling.get("label"):
            pts.append(f"本次已启用减量抽样（{sampling['label']}），仅作用于源日 SELECT，目标日清理仍保持完整幂等。")
        if not pts:
            pts.append("全部命中表均已通过安全边界与日期格式校验，可直接发起执行。")
        return pts

    def diagnose_failed_run(self, run_detail: Dict[str, Any]) -> Dict[str, Any]:
        """对失败或部分失败的审计批次做错误归因与排障建议."""
        run = run_detail.get("run") or {}
        items = run_detail.get("items") or []
        failed_items = [
            {
                "table": f"{it.get('schema_name')}.{it.get('table_name')}" if it.get("schema_name") else it.get("table_name"),
                "date": it.get("target_date"),
                "action": it.get("action_type"),
                "error": str(it.get("error_message") or "")[:300],
                "sql": str(it.get("executed_sql") or "")[:240],
            }
            for it in items
            if it.get("status") == "FAILED"
        ][:20]

        if not failed_items and not run.get("error_message") and str(run.get("status") or "").upper() != "TIMEOUT":
            return {
                "ok": True,
                "source": "heuristic_fallback",
                "model": "builtin-advisor",
                "diagnosis": "当前审计批次未检测到失败或超时异常，无需排障。",
                "can_retry": False,
            }

        tool_id = str(run.get("tool_id") or "")
        payload = {
            "tool_id": tool_id,
            "db_type": run.get("db_type"),
            "status": run.get("status"),
            "run_error": run.get("error_message"),
            "failed_steps": failed_items,
        }
        run_db_up = str(run.get("db_type") or "").strip().upper()
        is_inceptor_run = run_db_up in _INCEPTOR_DB_TYPES

        if tool_id == "dws_session_guard":
            if is_inceptor_run:
                sys_prompt = (
                    "你是星环 Inceptor / ArgoDB 集群锁与事务排障专家。"
                    "请分析以下 SHOW LOCKS / SHOW TRANSACTIONS / ABORT TRANSACTIONS / KILL QUERY 失败或超时明细，"
                    "用简洁中文输出：1) 核心根因；2) 立即处置建议（权限/残留事务/TDH Manager 处理）。"
                )
            else:
                sys_prompt = (
                    "你是华为 GaussDB(DWS) 与 PostgreSQL 集群锁阻塞排障专家。"
                    "请分析以下表锁清场/会话查杀失败或超时明细，用简洁中文输出：1) 核心根因；2) 立即处置建议（权限/上游重连风暴/事务锁）。"
                )
        elif tool_id == "ddl_extract_restore":
            sys_prompt = (
                "你是华为 GaussDB(DWS)、PostgreSQL 与星环 Inceptor / ArgoDB 跨库表结构同步排障专家。"
                "请分析以下 DDL 建表/备份重建/数据回插/外键应用失败明细，用简洁中文输出：1) 核心根因；2) 立即修复建议；3) 是否适合直接重试失败表。"
            )
        else:
            sys_prompt = (
                "你是数据库故障诊断专家（熟悉 DWS ORA、PostgreSQL、Inceptor ORC ACID、ArgoDB）。"
                "请分析以下执行失败明细，用简洁中文输出：1) 核心根因；2) 立即修复建议；3) 是否适合直接点击「失败表一键重试」。"
            )
        used_llm, raw_content, model_name = self._call_llm(
            [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
            ],
            max_tokens=550,
            temperature=0.1,
        )
        is_mock = "sdk mock llm" in raw_content.lower() or model_name == "sdk-mock-model"
        if used_llm and raw_content and not is_mock:
            return {
                "ok": True,
                "source": "llm",
                "model": model_name,
                "diagnosis": raw_content,
                "can_retry": bool(run.get("failed_table_names")),
            }

        # 本地确定性错误归因
        joined_err = " ".join([str(run.get("error_message") or "")] + [f["error"] for f in failed_items]).lower()
        is_inceptor_ctx = is_inceptor_run or any(
            k in joined_err
            for k in (
                "inceptor",
                "hiveserver2",
                "thrift",
                "holodesk",
                "stargate",
                "argodb",
                "shiva",
                "acidoutputformat",
                "hive.mapred.mode",
                "hive.crud.dynamic.partition",
                "20014",
                "20015",
                "20132",
                "10221",
            )
        )
        hints: List[str] = []
        if tool_id == "dws_session_guard":
            if is_inceptor_ctx:
                if any(k in joined_err for k in ("permission", "privilege", "admin", "denied", "access", "权限")):
                    hints.append("根因：当前星环账号缺少执行 ABORT TRANSACTIONS 或 KILL QUERY 的集群管理员权限。")
                    hints.append("建议：使用具备 Inceptor 管理员权限的账号重试，或在 TDH Manager 中处理目标事务/查询。")
                elif "diagnostic" in joined_err or "仅诊断" in joined_err or "表级锁" in joined_err:
                    hints.append("根因：仅探测到 ZooKeeper/MetaStore 表级锁记录，缺少可安全终止的事务号 (txnid) 或查询 ID。")
                    hints.append("建议：在 TDH Manager 或 Inceptor 控制台核对上游任务后人工释放，系统已避免危险的 UNLOCK TABLE。")
                elif str(run.get("status") or "").upper() == "TIMEOUT":
                    hints.append("根因：守护期间星环集群持续有新事务或查询抢占表锁，静默倒计时反复重置直至超时。")
                    hints.append("建议：先暂停上游调度任务后重新发起清场。")
                else:
                    first_err = failed_items[0]["error"] if failed_items else (run.get("error_message") or "未知异常")
                    hints.append(f"根因：星环锁/事务处置异常（{first_err}）。")
                    hints.append("建议：核查目标事务或查询是否已自然结束，必要时切换高权限账号重试。")
            elif any(k in joined_err for k in ("permission", "superuser", "member", "privilege", "权限")):
                hints.append("根因：当前数据库账号缺少终结目标会话的权限（DWS/PG 需为目标会话属主角色成员或高权限管理员）。")
                hints.append("建议：切换具备 SYSADMIN / 目标角色权限的数据源连接后再次执行清场。")
            elif str(run.get("status") or "").upper() == "TIMEOUT":
                hints.append("根因：守护期间持续有新查询或调度重连抢锁，导致静默倒计时反复重置直至触发超时兜底。")
                hints.append("建议：根据回执中的客户端 IP 与用户名，先暂停对应 BI 看板或 ETL 调度重试，再发起清场。")
            elif "execute direct" in joined_err or "node" in joined_err:
                hints.append("根因：跨 CN 节点下发 EXECUTE DIRECT ON 异常（节点不可达或当前账号无跨节点执行权限）。")
                hints.append("建议：核查 DWS 集群 CN 状态与账号权限，或在目标 CN 直连执行查杀。")
            else:
                first_err = failed_items[0]["error"] if failed_items else (run.get("error_message") or "未知异常")
                hints.append(f"根因：会话查杀异常（{first_err}）。")
                hints.append("建议：若目标会话为 idle in transaction，请确认动作模式为「强杀会话 (pg_terminate_backend)」而非温和取消。")
        elif is_inceptor_ctx:
            # 星环 Inceptor / ArgoDB 专属确定性排障（绝不误导用户使用 DWS pg_terminate_backend！）
            if any(k in joined_err for k in ("outofmemory", "gc overhead", "java heap", "executorlostfailure", "container killed")):
                hints.append("根因：星环 Inceptor / Spark 计算引擎内存不足 (OOM / GC Overhead / Executor 丢失)。")
                hints.append("建议：将并发线程数降为 1、缩减单批次覆盖天数，并核查 Inceptor Server / YARN 资源队列配置后重试失败表。")
            elif "10221" in joined_err or "acidoutputformat" in joined_err or ("overwrite" in joined_err and "not allowed" in joined_err):
                hints.append("根因：目标表使用 AcidOutputFormat (ORC ACID) 且集群启用了 ACID 事务管理器，星环 Inceptor 禁止执行 INSERT OVERWRITE (Error 10221)。")
                hints.append("建议：在策略中将星环写入模式切换为「ACID DML (DELETE + INSERT)」，或使用自动模式直走 ACID DELETE + INSERT INTO。")
            elif "20014" in joined_err or "non-existence partit" in joined_err or "nonexist_static_partition" in joined_err:
                hints.append("根因：Stargate / Holodesk 静态目标分区不存在 (Code=20014)，写入前需先预建目标分区。")
                hints.append("建议：核查目标分区边界与建分区权限（ALTER TABLE ... ADD PARTITION），重试将自动触发预建自愈。")
            elif "20015" in joined_err or "stargate.dynamic.partition" in joined_err:
                hints.append("根因：Stargate 动态分区开关未开启 (Code=20015)。")
                hints.append("建议：确认会话允许执行 SET stargate.dynamic.partition.enabled=true 后重试失败表。")
            elif "20132" in joined_err or "transaction.type" in joined_err or "10294" in joined_err or "10297" in joined_err:
                hints.append("根因：星环 Inceptor 事务会话模式未开启 (Code=20132 / transaction.type)。")
                hints.append("建议：在策略中配置 Inceptor transaction.type=inceptor（或留空由引擎自动自愈）后重试。")
            elif (
                "hive.crud.dynamic.partition" in joined_err
                or "crud.dynamic.partition" in joined_err
                or bool(_CRUD_DYN_CODE_RE.search(joined_err))
            ):
                hints.append("根因：星环 CRUD 动态分区写入开关未开启 (hive.crud.dynamic.partition / Code 11335..11397)。")
                hints.append("建议：确认会话允许执行 SET hive.crud.dynamic.partition=true 后直接点击「失败表一键重试」。")
            elif "hive.mapred.mode" in joined_err or "strict mode" in joined_err or "no partition predicate" in joined_err:
                hints.append("根因：星环集群开启了严格模式 (hive.mapred.mode=strict)，拦截了未带分区过滤条件的查询或写入。")
                hints.append("建议：确认日期字段为分区键，或在会话允许下启用 SET hive.mapred.mode=nonstrict 后重试。")
            elif any(
                k in joined_err
                for k in (
                    "lockexception",
                    "could not acquire lock",
                    "currently locked",
                    "transactionabortedexception",
                    "zookeeper",
                    "metastore",
                )
            ):
                hints.append("根因：星环 ZooKeeper / Shiva / MetaStore 并发锁竞争或事务锁等待冲突。")
                hints.append("建议：降低并发线程数至 1~2，可使用「表锁清场」(SHOW LOCKS / SHOW TRANSACTIONS / ABORT TRANSACTIONS) 排查阻塞事务后重试。")
            elif any(
                k in joined_err
                for k in (
                    "timed out",
                    "timeout",
                    "broken pipe",
                    "connection reset",
                    "eof",
                    "连接已断开",
                    "帧序",
                    "desync",
                    "ttransportexception",
                )
            ):
                hints.append("根因：星环 HiveServer2 Thrift 执行超时或传输链路中断（网络/空闲 TCP 断连或集群计算排队耗时过长）。")
                hints.append("建议：在策略中调高超时时间（建议 600~1800s）、将并发线程降至 1~2 并保持开启「瞬态异常重试」，随后点击「失败表一键重试」。")
            elif tool_id == "ddl_extract_restore" and ("holodesk" in joined_err or "shiva" in joined_err or "tblproperties" in joined_err):
                hints.append("根因：星环 Inceptor/ArgoDB Holodesk 表属性或底层 Shiva 存储元数据与目标集群不兼容（如物理表绑定、副本数或介质策略冲突）。")
                hints.append("建议：确认已剥离源库 TBLPROPERTIES（仅保留 STORED AS HOLODESK），并核查目标集群 Shiva TabletServer 节点数与副本配置。")
            elif tool_id == "ddl_extract_restore" and ("bucketed" in joined_err or ("transactional" in joined_err and "orc" in joined_err)):
                hints.append("根因：星环 Inceptor ORC ACID 事务表要求 STORED AS ORC 并配合 CLUSTERED BY (...) INTO N BUCKETS 分桶。")
                hints.append("建议：核查源表 DDL 是否包含分桶声明，或按目标集群规范改用 STORED AS HOLODESK。")
            elif "transaction" in joined_err or "acid" in joined_err or "delete" in joined_err:
                hints.append("根因：Inceptor 事务模式未开启或目标表非 ORC ACID / Holodesk 表不支持 DELETE。")
                hints.append("建议：在策略中填写 transaction.type=inceptor；若确认为非事务普通 Hive 分区表，可切换为 INSERT OVERWRITE 模式。")
            else:
                first_err = failed_items[0]["error"] if failed_items else (run.get("error_message") or "未知异常")
                hints.append(f"根因：星环 Inceptor 执行异常（{first_err}）。")
                hints.append("建议：核查星环集群任务日志、表权限与分区定义后，可点击「失败表一键重试」。")
        elif tool_id == "ddl_extract_restore":
            if "holodesk" in joined_err or "shiva" in joined_err or "tblproperties" in joined_err:
                hints.append("根因：星环 Inceptor/ArgoDB Holodesk 表属性或底层 Shiva 存储元数据与目标集群不兼容（如物理表绑定、副本数或介质策略冲突）。")
                hints.append("建议：确认已剥离源库 TBLPROPERTIES（仅保留 STORED AS HOLODESK），并核查目标集群 Shiva TabletServer 节点数与副本配置。")
            elif "bucketed" in joined_err or ("transactional" in joined_err and "orc" in joined_err):
                hints.append("根因：星环 Inceptor ORC ACID 事务表要求 STORED AS ORC 并配合 CLUSTERED BY (...) INTO N BUCKETS 分桶。")
                hints.append("建议：核查源表 DDL 是否包含分桶声明，或按目标集群规范改用 STORED AS HOLODESK。")
            elif "lock" in joined_err or "timeout" in joined_err:
                hints.append("根因：目标表被其他活跃查询或长事务持锁，触发 5s 锁等待超时保护，已安全回滚。")
                hints.append("建议：先使用「表锁清场」释放目标表锁，或适当调高锁超时后点击「重试失败表」。")
            elif "invalid input syntax" in joined_err or "cannot cast" in joined_err or "数据回插失败" in joined_err:
                hints.append("根因：新旧表同名字段类型变更，备份表历史脏数据无法直接强转为新类型。")
                hints.append("建议：清理脏数据或调整目标字段类型，也可将回插异常策略设为「保留备份表」后手工清洗回灌。")
            elif "foreign key" in joined_err or "referenced" in joined_err:
                hints.append("根因：Pass 2 延迟外键引用的父表或父表唯一键不存在，或历史数据不满足外键参照完整性。")
                hints.append("建议：确认父表已同步至目标库并具备主键/唯一索引后，单独补建该外键约束。")
            elif "permission" in joined_err or "privilege" in joined_err:
                hints.append("根因：目标库账号缺少 CREATE SCHEMA / CREATE TABLE / ALTER TABLE 权限。")
                hints.append("建议：切换具备目标 Schema 属主或 DDL 权限的连接后重试。")
            else:
                first_err = failed_items[0]["error"] if failed_items else (run.get("error_message") or "未知异常")
                hints.append(f"根因：表结构同步异常（{first_err}）。")
                hints.append("建议：核查清洗后的目标 DDL 兼容性，修复后可直接点击「重试失败表」。")
        elif "unique" in joined_err or "duplicate" in joined_err or "primary key" in joined_err:
            hints.append("根因：触发主键/唯一约束冲突（源表主键不含日期列，复制到新日期时键值重复）。")
            hints.append("建议：核查业务主键是否需要加入日期列，或在目标表中排除此类维表。")
        elif "lock" in joined_err or "timeout" in joined_err or "deadlock" in joined_err:
            hints.append("根因：目标表被其他 ETL/会话持锁导致等待超时或死锁。")
            hints.append("建议：等待持锁会话释放（或通过 DWS 会话查杀处理）后，直接点击「失败表一键重试」。")
        elif "10221" in joined_err or "acidoutputformat" in joined_err or ("overwrite" in joined_err and "not allowed" in joined_err):
            hints.append("根因：目标表使用 AcidOutputFormat (ORC ACID) 且集群开启了 ACID 事务管理器，星环 Inceptor 禁止执行 INSERT OVERWRITE (Error 10221)。")
            hints.append("建议：在高级选项将写入模式切换为「ACID DML (DELETE + INSERT)」，或升级至 v1.2.5+ 自动直走 ACID DELETE + INSERT INTO。")
        elif "transaction" in joined_err or "acid" in joined_err or "delete" in joined_err:
            hints.append("根因：Inceptor 事务模式未开启或目标表非 ORC ACID / Holodesk 表不支持 DELETE。")
            hints.append("建议：在高级选项填写 transaction.type=inceptor；若确认为非事务普通 Hive 分区表，可切换为 INSERT OVERWRITE 模式。")
        elif "partition" in joined_err or "split" in joined_err or "boundary" in joined_err:
            hints.append("根因：分区边界变更/分裂受限（可能存在不兼容分区边界或全局索引失效）。")
            hints.append("建议：勾选「自动附加 UPDATE GLOBAL INDEX」，或将分区策略切换为关闭 SPLIT 降级 DELETE 重试。")
        else:
            hints.append(f"共检测到 {len(failed_items)} 条失败步骤，首条报错：{failed_items[0]['error'] if failed_items else run.get('error_message')}")
            hints.append("建议：排查权限/磁盘/约束问题后，可直接使用「失败表一键重试」续跑失败表。")

        return {
            "ok": True,
            "source": "heuristic_fallback",
            "model": model_name or "builtin-advisor",
            "diagnosis": "\n".join(hints),
            "can_retry": bool(run.get("failed_table_names")),
        }
