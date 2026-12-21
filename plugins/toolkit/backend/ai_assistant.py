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

    def assist_copy_date_params(
        self,
        *,
        instruction: str,
        connection_id: str = "",
        catalog_tables: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """从自然语言指令中提取批量日期复制表单参数（仅回填表单，绝不自动执行）."""
        text = str(instruction or "").strip()
        if not text:
            raise ValueError("请输入自然语言需求描述")

        today_str = datetime.date.today().isoformat()
        sample_tables = (catalog_tables or [])[:40]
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
            '"notes": "一句话解释解析依据"}'
        )
        user_prompt = f"用户指令: {text}"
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
            eff_split = raw_split if raw_split in _VALID_SPLIT_MODES else "auto_maxvalue_and_gap"
            eff_inc = raw_inc if raw_inc in _VALID_INCEPTOR_MODES else "auto"
            return {
                "ok": True,
                "source": "llm",
                "model": model_name,
                "suggestion": {
                    "table_patterns": str(parsed.get("table_patterns") or "").strip(),
                    "date_column": str(parsed.get("date_column") or "").strip(),
                    "source_date": str(parsed.get("source_date") or "").strip(),
                    "target_date": str(parsed.get("target_date") or "").strip(),
                    "split_partition_mode": eff_split,
                    "inceptor_write_mode": eff_inc,
                    "notes": str(parsed.get("notes") or "由大模型从自然语言解析，请核对后执行预检").strip(),
                },
            }

        # 本地确定性规则兜底解析（兼容无大模型或离线沙箱）
        suggestion = self._heuristic_parse_params(text, catalog_tables=sample_tables)
        return {
            "ok": True,
            "source": "heuristic_fallback",
            "model": model_name or "builtin-rules",
            "suggestion": suggestion,
        }

    @staticmethod
    def _heuristic_parse_params(text: str, *, catalog_tables: Optional[List[str]] = None) -> Dict[str, Any]:
        today = datetime.date.today()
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

        split_mode = "disabled" if ("禁用 split" in text.lower() or "不要split" in text.lower() or "关闭split" in text.lower()) else "auto_maxvalue_and_gap"
        inc_mode = "acid_dml" if ("acid" in text.lower() or "delete" in text.lower()) else (
            "insert_overwrite" if "overwrite" in text.lower() else "auto"
        )
        return {
            "table_patterns": ", ".join(dict.fromkeys(tbl_hits)),
            "date_column": date_col,
            "source_date": source_date,
            "target_date": target_date,
            "split_partition_mode": split_mode,
            "inceptor_write_mode": inc_mode,
            "notes": "已由本地规则从文本中提取候选参数（未命中可用大模型或返回非 JSON，已自动兜底）",
        }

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
            if rebuilds > 0:
                pts.append(f"共有 {rebuilds} 张目标表已存在，将安全重命名备份为 _bak_ 并按同名列回插数据。")
            drop_warns = [t for t in tables if any("不在新结构中" in w for w in (t.get("warnings") or []))]
            if drop_warns:
                pts.append(f"{len(drop_warns)} 张表存在原列缺失（如 {drop_warns[0].get('fq_name')}），缺失列数据仅保留在备份表中。")
            if fks > 0:
                pts.append(f"检测到 {fks} 条外键约束，将在所有表建完并回插数据后的 Pass 2 统一应用。")
            if blocked > 0:
                pts.append(f"有 {blocked} 个对象被阻断（视图或 DDL 为空），执行时将自动排除。")
            if not pts:
                pts.append("全部表结构已通过方言清洗与冲突核验，可直接发起同步。")
            return pts

        if plan_result.get("source_date_overlap"):
            pts.append("来源基准日落入目标日期区间，已建议开启「自动跳过来源日」避免源数据被先清后写。")
        tables = plan_result.get("tables") or []
        blocked = [t for t in tables if t.get("status") == "BLOCKED"]
        if blocked:
            pts.append(
                f"共有 {len(blocked)} 张表被阻断（如 {blocked[0].get('fq_name')}），常见原因为缺失日期列、视图或非 ACID 非分区 Inceptor 表。"
            )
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
        if tool_id == "dws_session_guard":
            sys_prompt = (
                "你是华为 GaussDB(DWS) 与 PostgreSQL 集群锁阻塞排障专家。"
                "请分析以下表锁清场/会话查杀失败或超时明细，用简洁中文输出：1) 核心根因；2) 立即处置建议（权限/上游重连风暴/事务锁）。"
            )
        elif tool_id == "ddl_extract_restore":
            sys_prompt = (
                "你是华为 GaussDB(DWS) 与 PostgreSQL 跨库表结构同步排障专家。"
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
        hints: List[str] = []
        if tool_id == "dws_session_guard":
            if any(k in joined_err for k in ("permission", "superuser", "member", "privilege", "权限")):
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
