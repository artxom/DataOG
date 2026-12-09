"""Data.O.G v5.0.0 阶段二：存储过程 / SQL 代码血缘解析与可控多轮追问引擎 (lineage_service.py).

支持方言：
- 华为 DWS / openGauss / PostgreSQL (PL/pgSQL)
- Oracle / 达梦 DM8 (PL/SQL)
- 星环 Inceptor / Hive / Spark SQL (HQL / PLSQL)
- MySQL / OceanBase / Doris / StarRocks / TiDB

架构特性：
1. 静态预解析器 (`analyze_procedure_static`)：快速提取目标写入表、脚本内临时表/CTE、上游引用表与行号摘要，
   为大模型提供零遗漏结构图纸；
2. 可控多轮穿透闭环 (`LineageAnalyzerService`)：
   - 穿透内部临时表 (`src → tmp_1 → tmp_2 → target` 折算为 `src → target` 并保留链路轨迹)；
   - 自动识别尚未到达终点层（如 `stop_boundary="ods"`）的中间上游表，输出精准追问清单 `pending_requests`；
   - 支持用户针对指定上游表补充存储过程继续拼接穿透，或点击「以此为终点」立即收敛，也支持自然语言补充纠偏；
   - 支持结合目标连接真实元数据一键核验表/字段存在性与长度类型风险，最终一键写入链路映射表对；
3. 预留 v5.1.0 阶段三（AI Goal 自主跨 Schema 探索）扩展契约 (`lineage_source="goal_ai"`)。
"""

from __future__ import annotations

import datetime
import json
import re
import uuid
from typing import Any, Dict, List, Optional, Set, Tuple

from core.platform.context import PlatformContext
from core.platform.dialects import (
    analyze_cross_column_compatibility,
    clean_identifier_input,
    strip_sql_comments_preserve_literals,
)
from core.platform.llm_hub import extract_json_payload


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


_IDENT_PART = r'(?:"[^"]+"|`[^`]+`|\[[^\]]+\]|[A-Za-z_#\u4e00-\u9fff][A-Za-z0-9_$#\u4e00-\u9fff]*)'
_TABLE_REF_PAT = rf"({_IDENT_PART}(?:\s*\.\s*{_IDENT_PART})?)"

_TEMP_CREATE_RE = re.compile(
    rf"(?i)\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:GLOBAL\s+|LOCAL\s+)?(?:TEMP|TEMPORARY)\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?{_TABLE_REF_PAT}"
)
_CTAS_RE = re.compile(
    rf"(?i)\bCREATE\s+(?:OR\s+REPLACE\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?{_TABLE_REF_PAT}\s+AS\b"
)
_INSERT_RE = re.compile(
    rf"(?i)\bINSERT\s+(?:OVERWRITE\s+(?:TABLE\s+)?|INTO\s+(?:TABLE\s+)?){_TABLE_REF_PAT}"
)
_MERGE_RE = re.compile(rf"(?i)\bMERGE\s+INTO\s+{_TABLE_REF_PAT}")
_UPDATE_RE = re.compile(rf"(?i)\bUPDATE\s+{_TABLE_REF_PAT}\s+SET\b")
_FROM_JOIN_RE = re.compile(
    rf"(?i)\b(?:FROM|JOIN|USING)\s+{_TABLE_REF_PAT}"
)
_CTE_RE = re.compile(rf"(?i)(?:\bWITH|,)\s+({_IDENT_PART})\s+AS\s*\(")
_PROC_NAME_RE = re.compile(
    rf"(?i)\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:PROCEDURE|FUNCTION)\s+{_TABLE_REF_PAT}"
)

_SQL_STOP_KEYWORDS = frozenset(
    {
        "select", "where", "set", "values", "into", "dual", "lateral", "unnest",
        "table", "only", "inner", "left", "right", "full", "outer", "cross",
        "on", "and", "or", "group", "order", "having", "limit", "union", "all",
        "case", "when", "then", "else", "end", "as", "distinct", "exists", "not",
        "null", "true", "false", "current_date", "current_timestamp", "sysdate",
    }
)


def _clean_ref(raw: str) -> str:
    txt = str(raw or "").strip()
    parts = [clean_identifier_input(p) for p in txt.split(".")]
    parts = [p for p in parts if p]
    return ".".join(parts)


def _split_schema_table(ref: str, default_schema: str = "") -> Tuple[str, str]:
    cleaned = _clean_ref(ref)
    if "." in cleaned:
        s, t = cleaned.split(".", 1)
        return s.strip(), t.strip()
    return default_schema.strip(), cleaned.strip()


def _is_temp_like_name(ref: str) -> bool:
    _, tbl = _split_schema_table(ref)
    low = tbl.lower()
    return (
        low.startswith("#")
        or low.startswith("tmp_")
        or low.startswith("temp_")
        or low.startswith("t_tmp_")
        or low.endswith("_tmp")
        or low.endswith("_temp")
    )


def analyze_procedure_static(sql_text: str, filename: str = "script.sql") -> Dict[str, Any]:
    """静态预解析单份存储过程/SQL，提取写入目标表、内部临时表/CTE、引用上游表及存储过程名."""
    raw = str(sql_text or "")
    lines = raw.splitlines()
    stripped = strip_sql_comments_preserve_literals(raw)

    proc_names: List[str] = []
    for m in _PROC_NAME_RE.finditer(stripped):
        pn = _clean_ref(m.group(1))
        if pn and pn.lower() not in {x.lower() for x in proc_names}:
            proc_names.append(pn)

    cte_names: Set[str] = set()
    for m in _CTE_RE.finditer(stripped):
        cn = clean_identifier_input(m.group(1)).lower()
        if cn and cn not in _SQL_STOP_KEYWORDS:
            cte_names.add(cn)

    temp_tables: List[str] = []
    temp_low: Set[str] = set()
    for m in _TEMP_CREATE_RE.finditer(stripped):
        tn = _clean_ref(m.group(1))
        if tn and tn.lower() not in temp_low:
            temp_low.add(tn.lower())
            temp_tables.append(tn)

    written_tables: List[str] = []
    written_low: Set[str] = set()
    for pat in (_INSERT_RE, _MERGE_RE, _CTAS_RE, _UPDATE_RE):
        for m in pat.finditer(stripped):
            tn = _clean_ref(m.group(1))
            if not tn:
                continue
            tl = tn.lower()
            _, bare = _split_schema_table(tn)
            if bare.lower() in _SQL_STOP_KEYWORDS or bare.lower() in cte_names:
                continue
            if tl in temp_low or _is_temp_like_name(tn):
                if tl not in temp_low:
                    temp_low.add(tl)
                    temp_tables.append(tn)
                continue
            if tl not in written_low:
                written_low.add(tl)
                written_tables.append(tn)

    source_tables: List[str] = []
    source_low: Set[str] = set()
    for m in _FROM_JOIN_RE.finditer(stripped):
        tn = _clean_ref(m.group(1))
        if not tn:
            continue
        tl = tn.lower()
        _, bare = _split_schema_table(tn)
        if bare.lower() in _SQL_STOP_KEYWORDS or bare.lower() in cte_names:
            continue
        if tl in temp_low or _is_temp_like_name(tn):
            continue
        if tl not in source_low:
            source_low.add(tl)
            source_tables.append(tn)

    # 排除仅被写入且作为最终目标的表（避免自引用表误报缺失）
    pure_upstream = [s for s in source_tables if s.lower() not in written_low]

    return {
        "filename": filename,
        "line_count": len(lines),
        "char_count": len(raw),
        "procedures": proc_names,
        "target_tables": written_tables,
        "temp_tables": temp_tables,
        "source_tables": source_tables,
        "external_upstream_tables": pure_upstream,
    }


def _matches_stop_boundary(table_ref: str, stop_boundary: str) -> bool:
    """判定某上游表是否已抵达用户设定的终点层/表（如 'ods' 或 'ods,src_core'）."""
    sb = (stop_boundary or "").strip()
    if not sb:
        return False
    tokens = [t.strip().lower() for t in re.split(r"[,，;；\s]+", sb) if t.strip()]
    if not tokens:
        return False
    sch, tbl = _split_schema_table(table_ref)
    sch_l = sch.lower()
    tbl_l = tbl.lower()
    full_l = _clean_ref(table_ref).lower()
    for tok in tokens:
        if full_l == tok or sch_l == tok or tbl_l == tok:
            return True
        if tbl_l.startswith(tok + "_"):
            return True
    return False


def _format_numbered_script(filename: str, content: str, max_chars: int = 28000) -> str:
    lines = str(content or "").splitlines()
    out: List[str] = []
    total = 0
    for idx, ln in enumerate(lines, start=1):
        piece = f"L{idx}: {ln}"
        total += len(piece) + 1
        if total > max_chars:
            out.append(f"... (已截断，原文共 {len(lines)} 行)")
            break
        out.append(piece)
    return f"=== 文件: {filename} ({len(lines)} 行) ===\n" + "\n".join(out)


class LineageAnalyzerService:
    """阶段二：存储过程/SQL 血缘解析与可控多轮追问编排服务."""

    def __init__(self, ctx: PlatformContext, parent_service: Any) -> None:
        self.ctx = ctx
        self.parent = parent_service

    def create_session(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """创建血缘解析会话并执行首轮解析（支持上传多份存储过程或贴入 SQL 代码）."""
        self.parent._ensure_v5_tables()
        link = self.parent.resolve_active_link(payload.get("link_id"))
        raw_scripts = payload.get("scripts") or []
        if not isinstance(raw_scripts, list) or not raw_scripts:
            raise ValueError("请至少上传或粘贴一份存储过程 / SQL 脚本")

        scripts: List[Dict[str, Any]] = []
        for idx, sc in enumerate(raw_scripts, start=1):
            if not isinstance(sc, dict):
                continue
            txt = str(sc.get("content") or "").strip()
            if not txt:
                continue
            fname = str(sc.get("filename") or f"procedure_{idx}.sql").strip()
            static_info = analyze_procedure_static(txt, fname)
            scripts.append(
                {
                    "script_id": f"sc_{uuid.uuid4().hex[:8]}",
                    "filename": fname,
                    "for_table": str(sc.get("for_table") or "").strip(),
                    "content": txt,
                    "static": static_info,
                    "added_at": _now_str(),
                }
            )
        if not scripts:
            raise ValueError("上传的脚本内容为空，无法解析血缘")

        target_schema = clean_identifier_input(str(payload.get("target_schema") or ""))
        target_table = clean_identifier_input(str(payload.get("target_table") or ""))
        if "." in target_table and not target_schema:
            target_schema, target_table = _split_schema_table(target_table)
        if not target_table:
            # 从第一份脚本静态提取推断目标表
            inferred = (scripts[0]["static"].get("target_tables") or [""])[0]
            if inferred:
                inf_s, inf_t = _split_schema_table(inferred, link.get("default_target_schema") or "")
                target_schema = target_schema or inf_s
                target_table = inf_t

        dialect = str(payload.get("dialect") or link.get("target_db_type") or link.get("source_db_type") or "DWS").strip().upper()
        stop_boundary = str(payload.get("stop_boundary") or "").strip()
        provider_id = str(payload.get("provider_id") or "").strip()
        model = str(payload.get("model") or "").strip()
        user_note = str(payload.get("user_note") or "").strip()

        sid = f"lin_{uuid.uuid4().hex[:12]}"
        now = _now_str()
        title = str(payload.get("title") or "").strip() or (
            f"血缘解析 · {target_schema}.{target_table}".strip(".") if target_table else f"血缘解析 · {scripts[0]['filename']}"
        )

        chat_history: List[Dict[str, Any]] = [
            {
                "role": "user",
                "text": user_note or f"上传 {len(scripts)} 份脚本解析目标表 {target_schema}.{target_table or '(自动识别)'} 字段血缘",
                "scripts": [s["filename"] for s in scripts],
                "at": now,
            }
        ]

        with self.ctx.store.module_db(scope="private") as conn:
            conn.execute(
                """
                INSERT INTO cmp_lineage_sessions (
                    session_id, link_id, title, dialect, target_schema, target_table,
                    stop_boundary, provider_id, model, status,
                    scripts_json, graph_json, pending_requests_json, resolved_mappings_json,
                    terminal_tables_json, chat_history_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'analyzing', ?, '{}', '[]', '[]', '[]', ?, ?, ?)
                """,
                (
                    sid,
                    link["link_id"],
                    title[:90],
                    dialect,
                    target_schema,
                    target_table,
                    stop_boundary,
                    provider_id,
                    model,
                    json.dumps(scripts, ensure_ascii=False),
                    json.dumps(chat_history, ensure_ascii=False),
                    now,
                    now,
                ),
            )

        return self._run_llm_convergence(sid, user_instruction=user_note)

    def supply_upstream_script(self, session_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """用户补充 AI 追问的缺失上游表存储过程，触发增量拼接穿透."""
        sess = self.parent.get_lineage_session(session_id)
        if not sess:
            raise KeyError("未找到指定的血缘解析会话")
        raw_scripts = payload.get("scripts")
        if not raw_scripts and payload.get("content"):
            raw_scripts = [
                {
                    "filename": payload.get("filename") or f"{payload.get('for_table') or 'upstream'}.sql",
                    "content": payload.get("content"),
                    "for_table": payload.get("for_table") or "",
                }
            ]
        if not raw_scripts:
            raise ValueError("请提供需要补充的上游加工存储过程代码")

        scripts = list(sess.get("scripts") or [])
        added_names: List[str] = []
        supplied_tables: List[str] = []
        for idx, sc in enumerate(raw_scripts, start=1):
            txt = str(sc.get("content") or "").strip()
            if not txt:
                continue
            fname = str(sc.get("filename") or f"upstream_{len(scripts) + idx}.sql").strip()
            for_tbl = _clean_ref(str(sc.get("for_table") or ""))
            scripts.append(
                {
                    "script_id": f"sc_{uuid.uuid4().hex[:8]}",
                    "filename": fname,
                    "for_table": for_tbl,
                    "content": txt,
                    "static": analyze_procedure_static(txt, fname),
                    "added_at": _now_str(),
                }
            )
            added_names.append(fname)
            if for_tbl:
                supplied_tables.append(for_tbl)

        if not added_names:
            raise ValueError("补充的存储过程内容为空")

        user_note = str(payload.get("user_note") or "").strip()
        note_text = user_note or (
            f"已补充上游表 [{', '.join(supplied_tables)}] 的加工脚本: {', '.join(added_names)}"
            if supplied_tables
            else f"已补充加工脚本: {', '.join(added_names)}"
        )
        chat_history = list(sess.get("chat_history") or [])
        chat_history.append({"role": "user", "text": note_text, "scripts": added_names, "at": _now_str()})

        with self.ctx.store.module_db(scope="private") as conn:
            conn.execute(
                """
                UPDATE cmp_lineage_sessions
                SET scripts_json = ?, chat_history_json = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (
                    json.dumps(scripts, ensure_ascii=False),
                    json.dumps(chat_history, ensure_ascii=False),
                    _now_str(),
                    session_id,
                ),
            )
        return self._run_llm_convergence(
            session_id,
            user_instruction=f"{note_text}。请将新补充的存储过程与此前已解析血缘做跨层穿透拼接，折算到更上游源表字段，并更新仍缺失的上游追问清单。",
        )

    def mark_upstream_terminal(self, session_id: str, table_ref: str) -> Dict[str, Any]:
        """用户点击「以此为终点」：将该上游表标记为终态源表，立即移出待追问清单（零额外模型耗时）."""
        sess = self.parent.get_lineage_session(session_id)
        if not sess:
            raise KeyError("未找到指定的血缘解析会话")
        clean_tbl = _clean_ref(table_ref)
        if not clean_tbl:
            raise ValueError("缺少要标记为终点的表名")

        terminals = list(sess.get("terminal_tables") or [])
        if clean_tbl.lower() not in {t.lower() for t in terminals}:
            terminals.append(clean_tbl)

        pending = [
            req
            for req in (sess.get("pending_requests") or [])
            if _clean_ref(str(req.get("table_ref") or "")).lower() != clean_tbl.lower()
        ]
        next_status = "converged" if not pending else "awaiting_upstream"
        chat_history = list(sess.get("chat_history") or [])
        chat_history.append(
            {
                "role": "user",
                "text": f"已确认 [{clean_tbl}] 作为比对终态上游表，不再继续上追。",
                "at": _now_str(),
            }
        )
        with self.ctx.store.module_db(scope="private") as conn:
            conn.execute(
                """
                UPDATE cmp_lineage_sessions
                SET terminal_tables_json = ?, pending_requests_json = ?, status = ?,
                    chat_history_json = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (
                    json.dumps(terminals, ensure_ascii=False),
                    json.dumps(pending, ensure_ascii=False),
                    next_status,
                    json.dumps(chat_history, ensure_ascii=False),
                    _now_str(),
                    session_id,
                ),
            )
        return self._enrich_session_with_metadata(self.parent.get_lineage_session(session_id) or {})

    def followup_instruction(self, session_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """用户发送自然语言补充说明或纠偏指令，驱动 AI 修正字段血缘."""
        sess = self.parent.get_lineage_session(session_id)
        if not sess:
            raise KeyError("未找到指定的血缘解析会话")
        msg = str(payload.get("message") or "").strip()
        if not msg:
            raise ValueError("请输入补充说明内容")
        stop_boundary = payload.get("stop_boundary")
        chat_history = list(sess.get("chat_history") or [])
        chat_history.append({"role": "user", "text": msg, "at": _now_str()})
        with self.ctx.store.module_db(scope="private") as conn:
            conn.execute(
                """
                UPDATE cmp_lineage_sessions
                SET stop_boundary = COALESCE(?, stop_boundary), chat_history_json = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (
                    str(stop_boundary).strip() if stop_boundary is not None else None,
                    json.dumps(chat_history, ensure_ascii=False),
                    _now_str(),
                    session_id,
                ),
            )
        return self._run_llm_convergence(session_id, user_instruction=msg)

    def _run_llm_convergence(self, session_id: str, *, user_instruction: str = "") -> Dict[str, Any]:
        """调用大模型结合静态预解析与当前全部存储过程，产出结构化字段血缘与缺失上游追问清单."""
        sess = self.parent.get_lineage_session(session_id)
        if not sess:
            raise KeyError("未找到指定的血缘解析会话")

        link = self.parent.resolve_active_link(sess.get("link_id"))
        scripts = list(sess.get("scripts") or [])
        terminals = list(sess.get("terminal_tables") or [])
        stop_boundary = str(sess.get("stop_boundary") or "").strip()
        dialect = str(sess.get("dialect") or "DWS")
        target_schema = str(sess.get("target_schema") or link.get("default_target_schema") or "")
        target_table = str(sess.get("target_table") or "")

        # 汇总所有脚本静态解析图纸
        static_summary = [s.get("static") or analyze_procedure_static(s.get("content", ""), s.get("filename", "")) for s in scripts]
        supplied_targets: Set[str] = set()
        for st, sc in zip(static_summary, scripts):
            for t in st.get("target_tables") or []:
                supplied_targets.add(_clean_ref(t).lower())
            if sc.get("for_table"):
                supplied_targets.add(_clean_ref(sc["for_table"]).lower())

        # 若目标表在连接元数据中存在，把目标表真实字段清单喂给大模型以提升准确率
        tgt_meta_hint = ""
        tgt_cid = str(link.get("target_connection_id") or "")
        if tgt_cid and target_table:
            try:
                tmeta = self.ctx.metadata_hub.get_table_metadata(
                    tgt_cid, target_schema or "public", target_table, force_refresh=False
                )
                if tmeta.exists and tmeta.columns:
                    cols_str = ", ".join(f"{c.column_name} ({c.data_type})" for c in tmeta.columns[:80])
                    tgt_meta_hint = f"\n目标表 `{tmeta.schema_name}.{tmeta.table_name}` 数据库物理字段参考：{cols_str}"
            except Exception:
                pass

        # 校验 LLM 是否已配置；若未配置则给出清晰报错提示（不默默输出残缺假数据）
        resolved_llm = self.ctx.llm_hub.resolve_provider_and_model(
            provider_id=sess.get("provider_id") or "",
            model=sess.get("model") or "",
            require_ready=True,
        )
        assert resolved_llm is not None
        llm_prof, llm_model = resolved_llm

        system_prompt = (
            "你是资深金融数据仓库血缘解析专家，精通 DWS/openGauss/PostgreSQL (PL/pgSQL)、Oracle/DM8 (PL/SQL)、"
            "Inceptor/Hive/Spark SQL 与 MySQL/OceanBase。\n"
            "任务：根据用户提供的一份或多份存储过程/SQL 脚本，穿透所有内部临时表与 CTE，输出从终态上游表到目标表的精准字段级血缘映射，"
            "并主动识别哪些上游表还缺少其自身的加工存储过程，以结构化 JSON 发问。\n"
            "要求：\n"
            "1. 严禁虚构脚本中不存在的字段或表；\n"
            "2. 必须把 `源表 -> 临时表1 -> 临时表2 -> 目标表` 穿透折算为 `源表.源字段 -> 目标表.目标字段`，并在 `intermediate_path` 说明中间流转；\n"
            "3. 若某个上游表既不是用户设定的终点层（stop_boundary），也未在已标记终点表（terminal_tables）中，且当前脚本中未包含它的加工逻辑，请将其列入 `pending_requests`，清晰告知用户为什么需要提供它的完整加工存储过程以及它影响了哪些目标字段；\n"
            "4. 仅输出严格 JSON 对象，不要包含额外 Markdown 解释，JSON 结构如下：\n"
            "{\n"
            '  "target_schema": "目标Schema",\n'
            '  "target_table": "目标表名",\n'
            '  "assistant_summary": "一句简洁中文总结（不超过60字）",\n'
            '  "resolved_mappings": [\n'
            "    {\n"
            '      "source_schema": "上游Schema",\n'
            '      "source_table": "上游表名",\n'
            '      "source_col": "上游字段名",\n'
            '      "target_col": "目标字段名",\n'
            '      "transform_expr": "直取或具体加工表达式如 COALESCE(a,0)",\n'
            '      "intermediate_path": "可选，如 ods_a -> tmp_1 -> dwd_b",\n'
            '      "is_key": false,\n'
            '      "confidence": 0.95,\n'
            '      "evidence_ref": "filename:L120"\n'
            "    }\n"
            "  ],\n"
            '  "pending_requests": [\n'
            "    {\n"
            '      "table_ref": "schema.table",\n'
            '      "question": "请提供 schema.table 的完整加工存储过程以继续向上穿透",\n'
            '      "affected_target_cols": ["col1", "col2"],\n'
            '      "reason": "该表为目标表 5 个核心字段的上游来源，但当前未上传其加工脚本"\n'
            "    }\n"
            "  ],\n"
            '  "table_edges": [{"from": "s.t1", "to": "s.t2", "via_temp": ["tmp_1"]}]\n'
            "}"
        )

        # 拼接上下文（控制总长度适应模型窗口）
        per_script_cap = max(6000, min(28000, 72000 // max(1, len(scripts))))
        scripts_blob = "\n\n".join(
            _format_numbered_script(s["filename"], s["content"], max_chars=per_script_cap) for s in scripts
        )
        prior_mappings = sess.get("resolved_mappings") or []
        user_prompt = (
            f"数据库方言：{dialect}\n"
            f"目标表：{target_schema}.{target_table or '(请根据脚本自动识别)'}\n"
            f"预期穿透终点层/表 (stop_boundary)：{stop_boundary or '未指定（需追问所有未上传加工代码的非临时上游表）'}\n"
            f"用户已确认不再上追的终态表 (terminal_tables)：{json.dumps(terminals, ensure_ascii=False)}\n"
            f"静态预解析摘要：{json.dumps(static_summary, ensure_ascii=False)}"
            f"{tgt_meta_hint}\n"
        )
        if prior_mappings:
            user_prompt += f"上一轮已解析映射参考（共 {len(prior_mappings)} 条，请结合新脚本穿透更新）：{json.dumps(prior_mappings[:80], ensure_ascii=False)}\n"
        if user_instruction:
            user_prompt += f"\n本轮用户指令：{user_instruction}\n"
        user_prompt += f"\n以下是全部已上传的存储过程 / SQL 脚本：\n\n{scripts_blob}"

        resp = self.ctx.llm_hub.chat_completion(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            provider_id=llm_prof.provider_id,
            model=llm_model,
            temperature=0.1,
            max_tokens=4096,
            timeout_sec=120,
        )
        raw_reply = str(resp.get("content") or "")
        parsed = extract_json_payload(raw_reply)
        if not isinstance(parsed, dict):
            raise ValueError("大模型返回结果未能解析为结构化血缘 JSON，请重试或切换模型")

        res_tgt_schema = clean_identifier_input(str(parsed.get("target_schema") or target_schema or link.get("default_target_schema") or ""))
        res_tgt_table = clean_identifier_input(str(parsed.get("target_table") or target_table or ""))

        # 清洗 resolved_mappings
        cleaned_mappings: List[Dict[str, Any]] = []
        seen_pair_keys: Set[Tuple[str, str, str, str]] = set()
        for m in parsed.get("resolved_mappings") or []:
            if not isinstance(m, dict):
                continue
            s_sch = clean_identifier_input(str(m.get("source_schema") or ""))
            s_tbl = clean_identifier_input(str(m.get("source_table") or ""))
            if "." in s_tbl and not s_sch:
                s_sch, s_tbl = _split_schema_table(s_tbl)
            s_col = clean_identifier_input(str(m.get("source_col") or ""))
            t_col = clean_identifier_input(str(m.get("target_col") or ""))
            if not t_col and not s_col:
                continue
            pk = (s_sch.lower(), s_tbl.lower(), s_col.lower(), t_col.lower())
            if pk in seen_pair_keys:
                continue
            seen_pair_keys.add(pk)
            try:
                conf = max(0.0, min(1.0, float(m.get("confidence", 0.9))))
            except (TypeError, ValueError):
                conf = 0.9
            cleaned_mappings.append(
                {
                    "source_schema": s_sch,
                    "source_table": s_tbl,
                    "source_col": s_col,
                    "target_col": t_col,
                    "transform_expr": str(m.get("transform_expr") or "").strip()[:300],
                    "intermediate_path": str(m.get("intermediate_path") or "").strip()[:240],
                    "is_key": bool(m.get("is_key", False)),
                    "confidence": round(conf, 2),
                    "evidence_ref": str(m.get("evidence_ref") or "").strip()[:120],
                    "lineage_source": "code_ai",
                }
            )

        # 清洗 pending_requests（自动过滤掉用户已标记终点、已命中 stop_boundary、或已提供脚本的目标表）
        term_low = {t.lower() for t in terminals}
        tgt_full_low = f"{res_tgt_schema}.{res_tgt_table}".strip(".").lower()
        cleaned_pending: List[Dict[str, Any]] = []
        seen_req: Set[str] = set()
        for req in parsed.get("pending_requests") or []:
            if not isinstance(req, dict):
                continue
            tref = _clean_ref(str(req.get("table_ref") or ""))
            if not tref:
                continue
            tlow = tref.lower()
            _, bare = _split_schema_table(tref)
            if (
                tlow in seen_req
                or tlow in term_low
                or bare.lower() in term_low
                or tlow == tgt_full_low
                or tlow in supplied_targets
                or _is_temp_like_name(tref)
                or _matches_stop_boundary(tref, stop_boundary)
            ):
                continue
            seen_req.add(tlow)
            cleaned_pending.append(
                {
                    "table_ref": tref,
                    "question": str(req.get("question") or f"请提供 {tref} 的完整加工存储过程").strip()[:280],
                    "affected_target_cols": [str(c) for c in (req.get("affected_target_cols") or [])[:12]],
                    "reason": str(req.get("reason") or "").strip()[:240],
                }
            )

        assistant_summary = str(parsed.get("assistant_summary") or "").strip() or (
            f"已解析 {len(cleaned_mappings)} 条字段血缘"
            + (f"，待补充 {len(cleaned_pending)} 张上游表加工脚本" if cleaned_pending else "，血缘已全部收敛")
        )
        status = "awaiting_upstream" if cleaned_pending else "converged"
        graph_obj = {
            "table_edges": parsed.get("table_edges") if isinstance(parsed.get("table_edges"), list) else [],
            "static_summary": static_summary,
        }
        chat_history = list(sess.get("chat_history") or [])
        chat_history.append(
            {
                "role": "assistant",
                "text": assistant_summary,
                "resolved_count": len(cleaned_mappings),
                "pending_count": len(cleaned_pending),
                "at": _now_str(),
            }
        )

        with self.ctx.store.module_db(scope="private") as conn:
            conn.execute(
                """
                UPDATE cmp_lineage_sessions
                SET target_schema = ?, target_table = ?, provider_id = ?, model = ?,
                    status = ?, graph_json = ?, pending_requests_json = ?,
                    resolved_mappings_json = ?, chat_history_json = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (
                    res_tgt_schema,
                    res_tgt_table,
                    llm_prof.provider_id,
                    llm_model,
                    status,
                    json.dumps(graph_obj, ensure_ascii=False),
                    json.dumps(cleaned_pending, ensure_ascii=False),
                    json.dumps(cleaned_mappings, ensure_ascii=False),
                    json.dumps(chat_history, ensure_ascii=False),
                    _now_str(),
                    session_id,
                ),
            )
        return self._enrich_session_with_metadata(self.parent.get_lineage_session(session_id) or {})

    def _enrich_session_with_metadata(self, sess: Dict[str, Any]) -> Dict[str, Any]:
        """结合当前链路数据源缓存，标注每条血缘映射的物理存在性与跨方言类型兼容度."""
        link = self.parent.resolve_active_link(sess.get("link_id"))
        src_cid = str(link.get("source_connection_id") or "")
        tgt_cid = str(link.get("target_connection_id") or "")
        src_db_type = str(link.get("source_db_type") or "DWS")
        tgt_db_type = str(link.get("target_db_type") or "DWS")
        t_sch = str(sess.get("target_schema") or link.get("default_target_schema") or "public")
        t_tbl = str(sess.get("target_table") or "")

        tgt_cols_map: Dict[str, str] = {}
        if tgt_cid and t_tbl:
            try:
                tm = self.ctx.metadata_hub.get_table_metadata(tgt_cid, t_sch, t_tbl, force_refresh=False)
                if tm.exists:
                    tgt_cols_map = {clean_identifier_input(c.column_name).lower(): c.data_type for c in tm.columns}
            except Exception:
                pass

        src_cache: Dict[Tuple[str, str], Dict[str, str]] = {}
        enriched: List[Dict[str, Any]] = []
        for m in sess.get("resolved_mappings") or []:
            s_sch = str(m.get("source_schema") or link.get("default_source_schema") or "public")
            s_tbl = str(m.get("source_table") or "")
            s_col = str(m.get("source_col") or "")
            t_col = str(m.get("target_col") or "")
            s_type = ""
            s_exists = None
            if src_cid and s_tbl:
                sk = (s_sch.lower(), s_tbl.lower())
                if sk not in src_cache:
                    try:
                        sm = self.ctx.metadata_hub.get_table_metadata(src_cid, s_sch, s_tbl, force_refresh=False)
                        src_cache[sk] = (
                            {clean_identifier_input(c.column_name).lower(): c.data_type for c in sm.columns}
                            if sm.exists
                            else {}
                        )
                    except Exception:
                        src_cache[sk] = {}
                if src_cache[sk]:
                    s_type = src_cache[sk].get(s_col.lower(), "")
                    s_exists = bool(s_type)
            t_type = tgt_cols_map.get(t_col.lower(), "") if tgt_cols_map else ""
            t_exists = bool(t_type) if tgt_cols_map else None
            compat = (
                analyze_cross_column_compatibility(s_type, t_type, source_db_type=src_db_type, target_db_type=tgt_db_type)
                if (s_type and t_type)
                else None
            )
            enriched.append(
                {
                    **m,
                    "source_data_type": s_type,
                    "target_data_type": t_type,
                    "source_exists": s_exists,
                    "target_exists": t_exists,
                    "cross_compat": compat,
                }
            )
        return {**sess, "resolved_mappings": enriched}

    def commit_session_to_link(self, session_id: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """将已收敛的血缘映射正式写入当前链路的表对与字段映射（支持 N:1 多源表汇聚）."""
        sess = self.parent.get_lineage_session(session_id)
        if not sess:
            raise KeyError("未找到指定的血缘解析会话")
        opts = payload if isinstance(payload, dict) else {}
        link = self.parent.resolve_active_link(opts.get("link_id") or sess.get("link_id"))

        mappings = opts.get("mappings") if isinstance(opts.get("mappings"), list) else sess.get("resolved_mappings") or []
        if not mappings:
            raise ValueError("当前血缘会话暂无可写入的字段映射")

        t_sch = clean_identifier_input(str(opts.get("target_schema") or sess.get("target_schema") or link.get("default_target_schema") or "public"))
        t_tbl = clean_identifier_input(str(opts.get("target_table") or sess.get("target_table") or ""))
        if not t_tbl:
            raise ValueError("请指定写入的目标表名")

        # 统计最主要来源表（出现频次最高的来源表）作为表对主来源表，其余来源表记录在 source_table_override
        src_freq: Dict[Tuple[str, str], int] = {}
        for m in mappings:
            ss = clean_identifier_input(str(m.get("source_schema") or link.get("default_source_schema") or "public"))
            st = clean_identifier_input(str(m.get("source_table") or ""))
            if st:
                src_freq[(ss, st)] = src_freq.get((ss, st), 0) + 1

        primary_s_sch = clean_identifier_input(str(opts.get("primary_source_schema") or ""))
        primary_s_tbl = clean_identifier_input(str(opts.get("primary_source_table") or ""))
        if not primary_s_tbl and src_freq:
            (primary_s_sch, primary_s_tbl) = max(src_freq.items(), key=lambda kv: kv[1])[0]
        if not primary_s_sch:
            primary_s_sch = link.get("default_source_schema") or t_sch or "public"
        if not primary_s_tbl:
            primary_s_tbl = t_tbl

        table_key = self.parent.make_unique_table_key(
            link["link_id"], t_sch, t_tbl, primary_s_sch, primary_s_tbl
        )

        pairings_payload: List[Dict[str, Any]] = []
        for m in mappings:
            ss = clean_identifier_input(str(m.get("source_schema") or primary_s_sch))
            st = clean_identifier_input(str(m.get("source_table") or primary_s_tbl))
            s_col = clean_identifier_input(str(m.get("source_col") or ""))
            t_col = clean_identifier_input(str(m.get("target_col") or ""))
            if not s_col and not t_col:
                continue
            is_other_src = bool(st) and (
                st.lower() != primary_s_tbl.lower() or (ss and ss.lower() != primary_s_sch.lower())
            )
            tx = str(m.get("transform_expr") or "").strip()
            path = str(m.get("intermediate_path") or "").strip()
            combined_expr = f"{tx} ({path})" if (tx and path) else (tx or path)
            pairings_payload.append(
                {
                    "source_col": s_col,
                    "target_col": t_col,
                    "source_std_code": "",
                    "target_std_code": "",
                    "source_schema_override": ss if is_other_src else "",
                    "source_table_override": st if is_other_src else "",
                    "transform_expr": combined_expr[:300],
                    "lineage_source": "code_ai",
                    "is_key": bool(m.get("is_key", False)),
                    "confidence": float(m.get("confidence", 0.9) or 0.9),
                    "evidence_ref": str(m.get("evidence_ref") or ""),
                }
            )

        res = self.parent.save_pairings(
            std_table_key=table_key,
            source_schema=primary_s_sch,
            source_table=primary_s_tbl,
            target_schema=t_sch,
            target_table=t_tbl,
            pairings=pairings_payload,
            link_id=link["link_id"],
            lineage_mode="code_ai",
            sync_to_field_bindings=False,
            return_overview=False,
        )

        with self.ctx.store.module_db(scope="private") as conn:
            conn.execute(
                "UPDATE cmp_lineage_sessions SET status = 'committed', updated_at = ? WHERE session_id = ?",
                (_now_str(), session_id),
            )

        return {
            "ok": True,
            "session_id": session_id,
            "link_id": link["link_id"],
            "table_key": res.get("active_table_key") or table_key,
            "committed_count": len(pairings_payload),
            "source_tables_count": len(src_freq),
            "message": f"已将 {len(pairings_payload)} 条字段血缘写入链路 [{link['name']}] 的表对 {primary_s_tbl} → {t_tbl}",
        }
