"""XML 脚本自动改写 Stage 2：面向 `<class>` 级语义分批的 AI 手术刀增强与 6 道反幻觉/安全 XML 门禁.

核心设计原则：
1. 完整 `<class>` / 语句块语义切片（≤80 行整块送审；>80 行摘要为头 + manager + 热点 ±8 行 + 全列名表），
   按每批 `≤ 5 个块` 且 `≤ 180 行` 分批调用（带取消检测与进度回调），无热点 0 Token 短路；
2. 聚焦 6 类语义难题：`STALE_KEY_REPAIR`、`EXPR_OR_EMBEDDED_SQL`、`TYPE_STYLE_ADAPT`、
   `AMBIGUOUS_TABLE_DISAMBIG`、`FUZZY_COL_RENAME`、`GENERIC_XML_REWRITE`；
3. 6 道逐条增量反幻觉与安全 XML 门禁（单条拦截不连坐）：
   Gate 1 非空差异 -> Gate 2 长度膨胀防线 -> Gate 3 CRLF 精确锚定 ->
   Gate 4 纯标准库 expat 安全良构 XML 逐条试应用（阻断 <!ENTITY/内部 DTD，放行标准外部 DOCTYPE） ->
   Gate 5 全 <class> 作用域白名单 + 反回退 + keyAttributes 存在性硬约束 ->
   Gate 6 结构节点增删与 DTD/PI 注入守卫。
"""

from __future__ import annotations

import re
import time
import xml.parsers.expat as expat
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from modules.standard_migrator.sql_rewrite_llm import (
    _SAFE_SQL_CAST_WORDS,
    _locate_verbatim_near_line,
    _parse_llm_json_payload,
)
from modules.standard_migrator.sql_rewriter import (
    ChangeRegistry,
    RewriteAdvisory,
    RewritePatch,
    _build_line_offsets,
    _offset_to_line_col,
    apply_patches,
    build_unified_diff,
)
from modules.standard_migrator.xml_rewriter import (
    MetadataIndex,
    XmlElement,
    _extract_jbo_class_table_ref,
    scan_xml_structure,
)

_IDENT_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b")
_LABEL_ATTR_RE = re.compile(r"""\blabel\s*=\s*(?:"[^"]*"|'[^']*')""", re.I)
_KEY_ATTR_VAL_RE = re.compile(r"""\bkeyAttributes\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.I)
_PI_OR_DTD_RE = re.compile(r"(?:<\?|<!\s*DOCTYPE\b|<!\s*ENTITY\b)", re.I)
_PROLOG_START_RE = re.compile(r"^\s*(?:<\?xml\b|<!\s*DOCTYPE\b)", re.I)

_ALLOWED_XML_LLM_CATEGORIES: Set[str] = {
    "STALE_KEY_REPAIR",
    "EXPR_OR_EMBEDDED_SQL",
    "TYPE_STYLE_ADAPT",
    "AMBIGUOUS_TABLE_DISAMBIG",
    "FUZZY_COL_RENAME",
    "GENERIC_XML_REWRITE",
}

_STRUCTURAL_TAG_NAMES: Tuple[str, ...] = (
    "class",
    "package",
    "jbo",
    "attributes",
    "attribute",
    "manager",
    "managerproperties",
    "property",
    "mapper",
    "sqlmap",
    "resultmap",
    "constructor",
    "idarg",
    "arg",
    "id",
    "result",
    "select",
    "insert",
    "update",
    "delete",
    "sql",
    "hibernate-mapping",
)

_SAFE_XML_VOCAB: Set[str] = {
    # XML entities & standard attrs
    "amp", "lt", "gt", "quot", "apos",
    "xml", "version", "encoding", "utf",
    # JBO tags & attrs & types
    "jbo", "package", "class", "manager", "managerproperties", "property",
    "attributes", "attribute", "name", "label", "type", "length", "scale",
    "keyattributes", "briefattributes", "value", "table", "createkey",
    "query", "where", "orderby", "from", "select", "readonly", "nullable",
    "string", "decimal", "int", "integer", "long", "double", "float",
    "date", "datetime", "timestamp", "boolean", "bool", "clob", "blob",
    "true", "false", "o",
    # MyBatis / Hibernate tags & attrs & jdbcTypes
    "mapper", "namespace", "resultmap", "id", "result", "arg", "column",
    "jdbctype", "javatype", "typehandler", "association", "collection",
    "insert", "update", "delete", "sql", "include", "refid", "if", "test",
    "choose", "when", "otherwise", "trim", "prefix", "suffix", "prefixoverrides",
    "suffixoverrides", "foreach", "item", "index", "open", "close", "separator",
    "bind", "parametertype", "resulttype", "varchar", "char", "numeric",
    "bigint", "smallint", "tinyint", "time", "varbinary", "binary",
    "hibernate", "mapping", "entity", "field", "schema", "catalog",
} | {w.lower() for w in _SAFE_SQL_CAST_WORDS}


def _check_xml_well_formed_safe(xml_text: str, *, allow_fragment_wrap: bool = False) -> Tuple[bool, str]:
    """使用纯标准库 expat 校验良构性，基于解析器回调硬拦截 <!ENTITY/内部 DTD 子集与片段顶层杂散文本，放行标准外部 <!DOCTYPE>."""

    def _run_expat(src: str, *, strict_frag_root: bool = False) -> None:
        # Explicitly override encoding to UTF-8 because `src` is already a decoded Python str
        # (so XML headers declaring encoding="GBK"/"GB18030" do not fail with unsupported multi-byte encoding)
        parser = expat.ParserCreate("UTF-8")
        parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
        parser.ExternalEntityRefHandler = lambda *args: 0

        def _ban_entity(*args: Any) -> None:
            raise ValueError("ENTITY_FORBIDDEN")

        def _check_doctype(
            _doctype_name: Any, _system_id: Any, _public_id: Any, has_internal_subset: int
        ) -> None:
            if has_internal_subset:
                raise ValueError("DTD_INTERNAL_SUBSET_FORBIDDEN")

        parser.EntityDeclHandler = _ban_entity
        parser.UnparsedEntityDeclHandler = _ban_entity
        parser.NotationDeclHandler = _ban_entity
        parser.StartDoctypeDeclHandler = _check_doctype

        depth = [0]
        top_elems = [0]
        if strict_frag_root:
            def _on_start(_name: str, _attrs: Any) -> None:
                if depth[0] == 1:
                    top_elems[0] += 1
                depth[0] += 1

            def _on_end(_name: str) -> None:
                depth[0] -= 1

            def _on_cdata(data: str) -> None:
                if depth[0] == 1 and data.strip():
                    raise ValueError("TOP_LEVEL_TEXT_FORBIDDEN")

            parser.StartElementHandler = _on_start
            parser.EndElementHandler = _on_end
            parser.CharacterDataHandler = _on_cdata

        parser.Parse(src.encode("utf-8"), True)
        if strict_frag_root and top_elems[0] < 1:
            raise ValueError("EMPTY_FRAGMENT")

    try:
        _run_expat(xml_text)
        return True, ""
    except ValueError as vexc:
        vmsg = str(vexc)
        if "ENTITY_FORBIDDEN" in vmsg:
            return False, "禁止包含 <!ENTITY / <!NOTATION 实体声明（XXE 安全防线）"
        if "DTD_INTERNAL_SUBSET_FORBIDDEN" in vmsg:
            return False, "禁止包含 DTD 内部子集 `[...]`（XXE 安全防线）"
        return False, vmsg
    except Exception as exc:
        err_str = str(exc)
        if not allow_fragment_wrap or "junk after document element" not in err_str.lower():
            return False, err_str

    # Strict multi-element fragment fallback (only when NO <?xml / <!DOCTYPE prolog and zero stray top-level text)
    clean_src = xml_text.lstrip("\ufeff")
    if _PROLOG_START_RE.match(clean_src):
        return False, err_str
    wrapped = f"<__dataog_frag__>{clean_src}</__dataog_frag__>"
    try:
        _run_expat(wrapped, strict_frag_root=True)
        return True, ""
    except ValueError as vexc2:
        vmsg2 = str(vexc2)
        if "ENTITY_FORBIDDEN" in vmsg2:
            return False, "禁止包含 <!ENTITY / <!NOTATION 实体声明（XXE 安全防线）"
        if "DTD_INTERNAL_SUBSET_FORBIDDEN" in vmsg2:
            return False, "禁止包含 DTD 内部子集 `[...]`（XXE 安全防线）"
        if "TOP_LEVEL_TEXT_FORBIDDEN" in vmsg2:
            return False, "多节点片段顶层存在非 XML 杂散文本"
        return False, vmsg2
    except Exception as exc2:
        return False, str(exc2)


def _count_structural_tags(snippet: str) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for tag in _STRUCTURAL_TAG_NAMES:
        open_cnt = len(re.findall(rf"<\s*{re.escape(tag)}(?=[\s/>])", snippet, re.I))
        close_cnt = len(re.findall(rf"</\s*{re.escape(tag)}\s*>", snippet, re.I))
        counts[f"<{tag}"] = open_cnt
        counts[f"</{tag}"] = close_cnt
    return counts


def _extract_stage1_blocks(
    stage1_xml: str,
    profile: str,
) -> List[Dict[str, Any]]:
    """在应用 Stage 1 补丁后的 XML 上重新扫描块边界与全部列名（确保行号与属性列表 100% 同步）."""
    scan = scan_xml_structure(stage1_xml)
    offsets = scan.offsets
    blocks: List[Dict[str, Any]] = []

    if profile == "jbo":
        target_elems = [e for e in scan.all_elements if e.local_tag.lower() == "class"]
        for cls_el in target_elems:
            s_ln, _ = _offset_to_line_col(offsets, cls_el.start)
            open_end_ln, _ = _offset_to_line_col(offsets, max(cls_el.start, cls_el.open_end - 1))
            e_ln, _ = _offset_to_line_col(offsets, max(cls_el.start, cls_el.end - 1))
            table_ref, _ = _extract_jbo_class_table_ref(cls_el)
            attr_names: List[str] = []
            mgr_range: Optional[Tuple[int, int]] = None
            for ch in cls_el.children:
                lt = ch.local_tag.lower()
                if lt == "attributes":
                    for a in ch.children:
                        if a.local_tag.lower() == "attribute":
                            nm = a.attr_val("name").strip()
                            if nm:
                                attr_names.append(nm)
                elif lt == "attribute":
                    nm = ch.attr_val("name").strip()
                    if nm:
                        attr_names.append(nm)
                elif lt == "manager":
                    ms, _ = _offset_to_line_col(offsets, ch.start)
                    me, _ = _offset_to_line_col(offsets, max(ch.start, ch.end - 1))
                    mgr_range = (ms, me)
            blocks.append(
                {
                    "name": cls_el.attr_val("name").strip() or f"class@L{s_ln}",
                    "table_ref": table_ref,
                    "start_line": s_ln,
                    "header_end_line": open_end_ln,
                    "end_line": e_ln,
                    "start_offset": cls_el.start,
                    "end_offset": cls_el.end,
                    "attr_names": attr_names,
                    "manager_range": mgr_range,
                }
            )
    elif profile == "mybatis":
        mb_tags = {"resultmap", "select", "insert", "update", "delete", "sql"}
        for el in scan.all_elements:
            if el.local_tag.lower() in mb_tags:
                s_ln, _ = _offset_to_line_col(offsets, el.start)
                e_ln, _ = _offset_to_line_col(offsets, max(el.start, el.end - 1))
                col_names: List[str] = []
                for c in el.children:
                    clt = c.local_tag.lower()
                    if clt in ("id", "result", "arg", "idarg") and c.attr_val("column").strip():
                        col_names.append(c.attr_val("column").strip())
                    elif clt == "constructor":
                        for cch in c.children:
                            if cch.local_tag.lower() in ("idarg", "arg") and cch.attr_val("column").strip():
                                col_names.append(cch.attr_val("column").strip())
                blocks.append(
                    {
                        "name": f"{el.local_tag}#{el.attr_val('id') or s_ln}",
                        "table_ref": "",
                        "start_line": s_ln,
                        "header_end_line": s_ln,
                        "end_line": e_ln,
                        "start_offset": el.start,
                        "end_offset": el.end,
                        "attr_names": col_names,
                        "manager_range": None,
                    }
                )
    else:
        for el in scan.all_elements:
            if el.parent is not None:
                s_ln, _ = _offset_to_line_col(offsets, el.start)
                e_ln, _ = _offset_to_line_col(offsets, max(el.start, el.end - 1))
                if 1 <= (e_ln - s_ln + 1) <= 80:
                    blocks.append(
                        {
                            "name": f"{el.tag}@L{s_ln}",
                            "table_ref": "",
                            "start_line": s_ln,
                            "header_end_line": s_ln,
                            "end_line": e_ln,
                            "start_offset": el.start,
                            "end_offset": el.end,
                            "attr_names": [],
                            "manager_range": None,
                        }
                    )

    return blocks


def _build_block_slice_text(
    stage1_lines: Sequence[str],
    block: Dict[str, Any],
    hot_lines: Sequence[int],
) -> Tuple[str, int]:
    """构建单个 `<class>` / 语句块送审片段：≤80 行全量送出，>80 行摘要（头 + manager + 热点 ±8 行 + 全列名表）."""
    s_ln = max(1, int(block["start_line"]))
    e_ln = min(len(stage1_lines), int(block["end_line"]))
    span = e_ln - s_ln + 1

    if span <= 80:
        numbered = "\n".join(f"L{ln}| {stage1_lines[ln - 1]}" for ln in range(s_ln, e_ln + 1))
        return f"### 块 `{block['name']}` (L{s_ln}-L{e_ln})\n```xml\n{numbered}\n```", span

    # Large block (>80 lines): exact open tag header + manager + hotspot ±8 lines + compact column list
    hdr_end = max(s_ln + 3, int(block.get("header_end_line") or s_ln))
    keep: Set[int] = set(range(s_ln, min(e_ln, hdr_end) + 1))
    keep.add(e_ln)
    mgr = block.get("manager_range")
    if mgr:
        for ln in range(max(s_ln, mgr[0]), min(e_ln, mgr[1]) + 1):
            keep.add(ln)
    for hln in hot_lines:
        for ln in range(max(s_ln, hln - 8), min(e_ln, hln + 8) + 1):
            keep.add(ln)

    sorted_lns = sorted(keep)
    out_lines: List[str] = []
    prev = -1
    for ln in sorted_lns:
        if prev != -1 and ln > prev + 1:
            out_lines.append("... (已省略非热点属性行) ...")
        out_lines.append(f"L{ln}| {stage1_lines[ln - 1]}")
        prev = ln

    cols_hint = ""
    attrs = block.get("attr_names") or []
    if attrs:
        cols_hint = f"\n该 `<class>` 完整合法列名表（共 {len(attrs)} 列）：{', '.join(attrs[:120])}"
    return (
        f"### 块 `{block['name']}` (L{s_ln}-L{e_ln}，摘要视图){cols_hint}\n```xml\n"
        + "\n".join(out_lines)
        + "\n```",
        len(sorted_lns),
    )


def _select_and_batch_blocks(
    stage1_lines: Sequence[str],
    blocks: Sequence[Dict[str, Any]],
    focus_lines: Sequence[int],
    *,
    max_blocks_per_batch: int = 5,
    max_lines_per_batch: int = 180,
    max_total_blocks: int = 20,
) -> List[List[Tuple[Dict[str, Any], str, int]]]:
    """将命中的 `<class>` / 语句块按每批 ≤5 块且 ≤180 行分批."""
    total_lines = len(stage1_lines)
    if total_lines == 0 or not focus_lines:
        return []

    # Map each focus line to smallest enclosing block (or synthetic ±10 line fallback block)
    chosen: Dict[Tuple[int, int], Tuple[Dict[str, Any], List[int]]] = {}
    for fln in sorted(set(ln for ln in focus_lines if 1 <= ln <= total_lines)):
        enclosing = [b for b in blocks if b["start_line"] <= fln <= b["end_line"]]
        if enclosing:
            enclosing.sort(key=lambda b: (b["end_line"] - b["start_line"]))
            blk = enclosing[0]
        else:
            s = max(1, fln - 10)
            e = min(total_lines, fln + 10)
            blk = {
                "name": f"window@L{s}-L{e}",
                "start_line": s,
                "end_line": e,
                "start_offset": 0,
                "end_offset": 0,
                "attr_names": [],
                "manager_range": None,
            }
        key = (blk["start_line"], blk["end_line"])
        if key not in chosen:
            chosen[key] = (blk, [fln])
        else:
            chosen[key][1].append(fln)

    ordered = sorted(chosen.values(), key=lambda pair: pair[0]["start_line"])[:max_total_blocks]

    batches: List[List[Tuple[Dict[str, Any], str, int]]] = []
    cur_batch: List[Tuple[Dict[str, Any], str, int]] = []
    cur_lines = 0
    for blk, hlines in ordered:
        text, lcnt = _build_block_slice_text(stage1_lines, blk, hlines)
        if cur_batch and (
            len(cur_batch) >= max_blocks_per_batch or cur_lines + lcnt > max_lines_per_batch
        ):
            batches.append(cur_batch)
            cur_batch = []
            cur_lines = 0
        cur_batch.append((blk, text, lcnt))
        cur_lines += lcnt
    if cur_batch:
        batches.append(cur_batch)
    return batches


def _build_xml_surgical_messages(
    *,
    profile: str,
    batch_items: Sequence[Tuple[Dict[str, Any], str, int]],
    advisories: Sequence[RewriteAdvisory],
    registry: ChangeRegistry,
    metadata_index: Optional[MetadataIndex],
    dialect: str,
    llm_audit: bool,
) -> List[Dict[str, str]]:
    min_ln = min(b["start_line"] for b, _, _ in batch_items)
    max_ln = max(b["end_line"] for b, _, _ in batch_items)

    # Filter advisories relevant to this batch's line range
    adv_lines: List[str] = []
    batch_tables: Set[str] = set()
    for blk, _, _ in batch_items:
        nm = str(blk.get("name") or "").lower()
        if nm:
            batch_tables.add(nm)
        tref = str(blk.get("table_ref") or "").strip().lower()
        if tref:
            batch_tables.add(tref)
            if "." in tref:
                batch_tables.add(tref.split(".", 1)[1])
    for a in advisories:
        if not (min_ln <= a.line <= max_ln):
            continue
        if not a.needs_llm and not llm_audit:
            continue
        if a.table_name:
            for t in a.table_name.split(","):
                if t.strip():
                    batch_tables.add(t.strip().lower())
        adv_lines.append(
            f"- L{a.line} [{a.category}/{a.risk_level}] {a.schema_name}.{a.table_name}.{a.column_name}: {a.message}"
        )

    # Relevant changelog mappings
    map_lines: List[str] = []
    for m in registry.mappings:
        if batch_tables and m.table_name.lower() not in batch_tables and m.table_fqn.lower() not in batch_tables:
            continue
        map_lines.append(
            f"- {m.table_fqn}: `{m.original_col_name}` ({m.original_col_type or '?'}) "
            f"-> `{m.current_col_name}` ({m.current_col_type or '?'}) [{m.risk_level}]"
        )
        if len(map_lines) >= 80:
            break
    if not map_lines:
        for m in registry.mappings[:50]:
            map_lines.append(
                f"- {m.table_fqn}: `{m.original_col_name}` ({m.original_col_type or '?'}) "
                f"-> `{m.current_col_name}` ({m.current_col_type or '?'}) [{m.risk_level}]"
            )

    # Relevant workspace metadata cache (PKs + column list) for STALE_KEY_REPAIR / offline drift
    meta_lines: List[str] = []
    if metadata_index is not None:
        for (_s_l, t_l), mspec in metadata_index.by_schema_table.items():
            if batch_tables and t_l not in batch_tables and mspec.fqn.lower() not in batch_tables:
                continue
            pk_str = ",".join(mspec.primary_keys) if mspec.primary_keys else "(无)"
            cols_preview = ", ".join(
                f"{c.column_name}:{c.data_type or c.normalized_type}"
                for c in list(mspec.columns.values())[:40]
            )
            meta_lines.append(f"- {mspec.fqn} | PK=[{pk_str}] | 列=[{cols_preview}]")
            if len(meta_lines) >= 20:
                break

    sys_prompt = (
        "你是 Data.O.G 企业级数据治理 XML 手术刀改写审核引擎。"
        "前置确定性规则引擎已完成绝大多数高置信改名、类型同步与常规 SQL 投影；"
        "你仅需针对以下 XML 语义块中的剩余热点问题，输出极简局部补丁：\n"
        "1. STALE_KEY_REPAIR：修复 `<class keyAttributes=\"...\">` 中指向已不存在列的陈旧孤儿主键（新键名必须真实存在于该 `<class>` 的 `<attribute name>` 中）；\n"
        "2. EXPR_OR_EMBEDDED_SQL：修复表达式列名（如 `count(OLD_COL)`）或复杂动态内嵌 SQL；\n"
        "3. TYPE_STYLE_ADAPT：为 BOOL/JSON/BINARY 等特殊 SQL 类型适配合理的 JBO `type`/`length` 风格（保守原则，不强改其他无变更列）；\n"
        "4. AMBIGUOUS_TABLE_DISAMBIG：对多 Schema 同名表依据字段上下文完成精准改写；\n"
        "5. FUZZY_COL_RENAME：对去下划线模糊候选或 DBA 线下改名失踪列结合台账与元数据缓存做精准改名（绝不剥离标准名中的下划线）；\n"
        "6. GENERIC_XML_REWRITE：对通用 XML 配置文件中的旧表/旧列引用做最小局部补丁。\n\n"
        "【6 道铁律（违反任意一条将被逐条拦截丢弃）】：\n"
        "- 仅输出合法 JSON 对象，禁止任何多余文本。\n"
        "- `original_snippet` 必须与送审块中对应行（不含 `Lxx| ` 前缀）一字不差完全匹配，且尽量短小。\n"
        "- 替换后必须保持 XML 严格良构；禁止增删 `<class>`/`<package>`/`<mapper>`/`<resultMap>` 节点；禁止自动删除重复节点；禁止注入 DTD/ENTITY/PI。\n"
        "- 严禁发明台账与当前类/元数据中不存在的列名；严禁撤回规则引擎已改好的新列名；`keyAttributes` 中每个键名必须存在于当前 `<class>` 的 `<attribute>` 中。\n\n"
        "JSON 输出格式：\n"
        '{"patches": [{"line": 12, "original_snippet": "...", "rewritten_snippet": "...", '
        '"category": "STALE_KEY_REPAIR|EXPR_OR_EMBEDDED_SQL|TYPE_STYLE_ADAPT|AMBIGUOUS_TABLE_DISAMBIG|FUZZY_COL_RENAME|GENERIC_XML_REWRITE", '
        '"confidence": "HIGH|MEDIUM|LOW", "reason": "中文简明理由", "mapping_ref": "schema.table.col"}], "notes": ["..."]}'
    )

    user_parts = [
        f"XML 方言 Profile：{profile} | 目标数据库方言：{dialect or 'DWS'}",
        "## 相关字段变更台账（唯一事实来源）\n" + ("\n".join(map_lines) or "- （当前台账为空，以库表元数据缓存与结构健康为准）"),
    ]
    if meta_lines:
        user_parts.append("## 工作区库表元数据缓存（含主键与当前物理列）\n" + "\n".join(meta_lines))
    user_parts.append(
        "## 待处理热点预警\n" + ("\n".join(adv_lines[:40]) or "- （常规复核切片，确认是否存在遗漏改写）")
    )
    user_parts.append(
        "## 待审 XML 语义块（已应用确定性高置信补丁，行首 Lxx| 为真实行号）\n\n"
        + "\n\n".join(txt for _, txt, _ in batch_items)
    )

    return [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": "\n\n".join(user_parts)},
    ]


def _extract_class_key_and_attrs_around_line(
    xml_text: str, target_line: int
) -> Optional[Tuple[str, Set[str]]]:
    """从 XML 中提取包含 target_line 的 JBO `<class>` 的 (keyAttributes 值, 全部 `<attribute name>` 小写集合)."""
    scan = scan_xml_structure(xml_text)
    offsets = scan.offsets
    best_cls: Optional[XmlElement] = None
    best_span = 10**9
    for el in scan.all_elements:
        if el.local_tag.lower() != "class":
            continue
        s_ln, _ = _offset_to_line_col(offsets, el.start)
        e_ln, _ = _offset_to_line_col(offsets, max(el.start, el.end - 1))
        if s_ln <= target_line <= e_ln and (e_ln - s_ln) < best_span:
            best_cls = el
            best_span = e_ln - s_ln
    if best_cls is None:
        return None
    names: Set[str] = set()
    for ch in best_cls.children:
        if ch.local_tag.lower() == "attributes":
            for a in ch.children:
                if a.local_tag.lower() == "attribute":
                    nm = a.attr_val("name").strip().lower()
                    if nm:
                        names.add(nm)
        elif ch.local_tag.lower() == "attribute":
            nm = ch.attr_val("name").strip().lower()
            if nm:
                names.add(nm)
    return best_cls.attr_val("keyAttributes").strip(), names


def enhance_xml_rewrite_with_llm(
    *,
    original_xml: str,
    det_result: Dict[str, Any],
    registry: ChangeRegistry,
    llm_hub: Any,
    metadata_index: Optional[MetadataIndex] = None,
    provider_id: str = "",
    model: str = "",
    dialect: str = "DWS",
    llm_audit: bool = False,
    cancel_check: Optional[Callable[[], bool]] = None,
    progress_cb: Optional[Callable[[int, int, str], None]] = None,
) -> Dict[str, Any]:
    """在 Stage 1 XML 确定性结果之上执行 `<class>` 级分批 AI 手术刀增强，并通过 6 道反幻觉与安全 XML 门禁."""
    patches: List[RewritePatch] = list(det_result.get("patches") or [])
    advisories: List[RewriteAdvisory] = list(det_result.get("advisories") or [])
    profile = str(det_result.get("profile") or "jbo")

    llm_meta: Dict[str, Any] = {
        "used": False,
        "provider_id": provider_id or "",
        "model": model or "",
        "hunks_sent": 0,
        "batches_sent": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "latency_ms": 0,
        "accepted_patches": 0,
        "rejected_patches": 0,
        "rejected_reasons": [],
        "notes": [],
        "skipped_reason": "",
        "error": "",
    }

    focus_lines: List[int] = [a.line for a in advisories if a.needs_llm]
    for p in patches:
        if p.confidence == "MEDIUM" and not p.selected:
            focus_lines.append(p.line)
    if llm_audit and not focus_lines:
        focus_lines = [p.line for p in patches[:12]]
        if not focus_lines:
            focus_lines = [a.line for a in advisories[:12]]

    if not focus_lines:
        llm_meta["skipped_reason"] = (
            "确定性规则引擎已 100% 覆盖全部命中项，无陈旧主键、歧义表或待判定热点，已自动跳过大模型调用（0 Token）"
        )
        out = dict(det_result)
        out["llm_meta"] = llm_meta
        return out

    if llm_hub is None:
        llm_meta["skipped_reason"] = "未初始化 LLMHub，仅输出确定性规则结果"
        out = dict(det_result)
        out["llm_meta"] = llm_meta
        return out

    try:
        resolved = llm_hub.resolve_provider_and_model(
            provider_id=provider_id, model=model, require_ready=True
        )
    except Exception as exc:
        llm_meta["skipped_reason"] = f"大模型未就绪（{exc}），已优雅降级为纯确定性规则结果"
        out = dict(det_result)
        out["llm_meta"] = llm_meta
        return out

    if not resolved:
        llm_meta["skipped_reason"] = "当前未配置可用的大模型服务商，已优雅降级为纯确定性规则结果"
        out = dict(det_result)
        out["llm_meta"] = llm_meta
        return out

    prof, eff_model = resolved
    llm_meta["provider_id"] = prof.provider_id
    llm_meta["model"] = eff_model

    stage1_xml = apply_patches(original_xml, patches)
    stage1_lines = stage1_xml.splitlines()
    stage1_offsets = _build_line_offsets(stage1_xml)
    stage1_blocks = _extract_stage1_blocks(stage1_xml, profile)

    batches = _select_and_batch_blocks(
        stage1_lines,
        stage1_blocks,
        focus_lines,
        max_blocks_per_batch=5,
        max_lines_per_batch=180,
    )
    if not batches:
        llm_meta["skipped_reason"] = "未提取到有效热点语义块"
        out = dict(det_result)
        out["llm_meta"] = llm_meta
        return out

    # Determine whether stage1_xml itself requires fragment wrapping (e.g. pasted multi-<class> snippet)
    stage1_direct_ok, _ = _check_xml_well_formed_safe(stage1_xml, allow_fragment_wrap=False)
    allow_frag_wrap = not stage1_direct_ok

    # Build global target & anti-reversion sets
    valid_targets: Set[str] = set(registry.all_target_col_names)
    reverted_old_names: Set[str] = set()
    for m in registry.mappings:
        if not m.name_changed:
            continue
        if m.original_col_name and m.original_col_name.lower() not in valid_targets:
            reverted_old_names.add(m.original_col_name.lower())
        for hist in m.historical_names:
            h_l = (hist or "").strip().lower()
            if h_l and h_l not in valid_targets:
                reverted_old_names.add(h_l)

    meta_all_cols: Set[str] = set(metadata_index.all_column_names) if metadata_index is not None else set()
    for _k, cset in registry.metadata_cols.items():
        meta_all_cols |= cset

    accepted_llm_patches: List[RewritePatch] = []
    occupied_spans_stage1: List[Tuple[int, int]] = []
    rejected_reasons: List[str] = []
    all_notes: List[str] = []
    next_seq = len(patches) + 1
    # Only advance selected_running_xml when preselect=True so a default-selected HIGH patch
    # can NEVER pass Gate 4/5c by silently depending on an earlier unselected MEDIUM/LOW patch!
    selected_running_xml = stage1_xml
    selected_line_delta = 0

    t0 = time.perf_counter()
    total_batches = len(batches)

    for b_idx, batch_items in enumerate(batches, start=1):
        if cancel_check and cancel_check():
            raise ValueError("任务已取消")
        if progress_cb:
            progress_cb(b_idx, total_batches, f"第 {b_idx}/{total_batches} 批（{len(batch_items)} 个 XML 语义块）")

        messages = _build_xml_surgical_messages(
            profile=profile,
            batch_items=batch_items,
            advisories=advisories,
            registry=registry,
            metadata_index=metadata_index,
            dialect=dialect,
            llm_audit=llm_audit,
        )

        try:
            resp = llm_hub.chat_completion(
                messages=messages,
                provider_id=prof.provider_id,
                model=eff_model,
                temperature=0.0,
                max_tokens=2048,
                timeout_sec=45.0,
                thinking_mode="off",
                retry_on_transient=True,
                max_retries=1,
                cancel_check=cancel_check,
                auto_continue_on_length=False,
            )
        except Exception as exc:
            llm_meta["error"] = str(exc)
            if not llm_meta["used"]:
                llm_meta["latency_ms"] = int((time.perf_counter() - t0) * 1000)
                llm_meta["skipped_reason"] = f"大模型调用失败（{exc}），已保留 100% 确定性规则改写结果"
                out = dict(det_result)
                out["llm_meta"] = llm_meta
                return out
            rejected_reasons.append(f"批次#{b_idx} 调用失败: {exc}")
            continue

        llm_meta["used"] = True
        llm_meta["batches_sent"] += 1
        llm_meta["hunks_sent"] += len(batch_items)
        usage = resp.get("usage") if isinstance(resp.get("usage"), dict) else {}
        pt = int(usage.get("prompt_tokens") or 0)
        ct = int(usage.get("completion_tokens") or 0)
        tt = int(usage.get("total_tokens") or (pt + ct))
        llm_meta["prompt_tokens"] += pt
        llm_meta["completion_tokens"] += ct
        llm_meta["total_tokens"] += tt

        parsed = _parse_llm_json_payload(str(resp.get("content") or ""))
        raw_patches = parsed.get("patches") if isinstance(parsed.get("patches"), list) else []
        raw_notes = parsed.get("notes") if isinstance(parsed.get("notes"), list) else []
        for n_item in raw_notes:
            s_n = str(n_item).strip()
            if s_n and s_n not in all_notes:
                all_notes.append(s_n)

        for p_idx, item in enumerate(raw_patches, start=1):
            if not isinstance(item, dict):
                rejected_reasons.append(f"批次#{b_idx} 补丁#{p_idx}: 非法对象结构")
                continue

            orig_snip = str(item.get("original_snippet") or "")
            new_snip = str(item.get("rewritten_snippet") or "")
            cat = str(item.get("category") or "GENERIC_XML_REWRITE").strip().upper()
            if cat not in _ALLOWED_XML_LLM_CATEGORIES:
                cat = "GENERIC_XML_REWRITE"
            conf = str(item.get("confidence") or "MEDIUM").strip().upper()
            if conf not in ("HIGH", "MEDIUM", "LOW"):
                conf = "MEDIUM"
            reason = str(item.get("reason") or "AI 手术刀 XML 改写建议").strip()
            mref = str(item.get("mapping_ref") or "").strip()
            try:
                req_line = int(item.get("line") or 1)
            except (TypeError, ValueError):
                req_line = 1

            # Gate 1: Non-empty & distinct
            if not orig_snip.strip() or orig_snip == new_snip:
                rejected_reasons.append(f"L{req_line}: 原片段为空或与改写片段一致")
                continue

            # Gate 2: Size inflation bound
            if len(new_snip) > max(280, len(orig_snip) * 4):
                rejected_reasons.append(f"L{req_line}: 替换片段膨胀过度，疑似整块重写")
                continue

            # Gate 6 (early check): Structural node guard & DTD/PI injection defense
            if _PI_OR_DTD_RE.search(new_snip) and not _PI_OR_DTD_RE.search(orig_snip):
                rejected_reasons.append(f"L{req_line}: 禁止在局部补丁中注入 DTD/ENTITY/PI 指令")
                continue
            if new_snip.count("<![CDATA[") != orig_snip.count("<![CDATA[") or new_snip.count("]]>") != orig_snip.count("]]>"):
                rejected_reasons.append(f"L{req_line}: 禁止增删或破坏 CDATA 边界")
                continue
            if _count_structural_tags(orig_snip) != _count_structural_tags(new_snip):
                rejected_reasons.append(f"L{req_line}: 禁止 AI 增删 <class>/<attribute>/<package>/<mapper>/<resultMap> 等结构或成员节点")
                continue

            # Gate 3: Verbatim anchor in stage1_xml (CRLF-aware & non-overlapping)
            loc = _locate_verbatim_near_line(
                stage1_xml,
                stage1_offsets,
                req_line,
                orig_snip,
                window_radius=3,
                occupied_spans=occupied_spans_stage1,
            )
            if loc is None:
                rejected_reasons.append(f"L{req_line}: 原始片段未在对应行附近精确匹配或与已有补丁重叠，已拦截")
                continue
            sp_s, sp_e, actual_ln, actual_cl, matched_orig, used_crlf = loc
            eff_orig = matched_orig
            eff_new = new_snip.replace("\r\n", "\n").replace("\n", "\r\n") if used_crlf else new_snip

            preselect = conf == "HIGH" and cat in (
                "STALE_KEY_REPAIR",
                "EXPR_OR_EMBEDDED_SQL",
                "AMBIGUOUS_TABLE_DISAMBIG",
                "FUZZY_COL_RENAME",
                "TYPE_STYLE_ADAPT",
            )

            # Gate 4: Incremental safe well-formed XML trial application via expat on selected_running_xml
            run_offsets = _build_line_offsets(selected_running_xml)
            run_loc = _locate_verbatim_near_line(
                selected_running_xml,
                run_offsets,
                actual_ln,
                eff_orig,
                window_radius=5 + abs(selected_line_delta),
            )
            if run_loc is None:
                rejected_reasons.append(f"L{actual_ln}: 增量试应用无法在当前 XML 上定位原片段，已拦截")
                continue
            r_s, r_e, cand_ln, _, _, _ = run_loc
            candidate_xml = selected_running_xml[:r_s] + eff_new + selected_running_xml[r_e:]
            wf_ok, wf_err = _check_xml_well_formed_safe(candidate_xml, allow_fragment_wrap=allow_frag_wrap)
            if not wf_ok:
                rejected_reasons.append(f"L{actual_ln}: 安全 XML 良构校验失败（{wf_err}），已单条拦截")
                continue

            # Gate 5: Full <class> scope whitelist + anti-reversion + keyAttributes referential integrity
            orig_no_label = _LABEL_ATTR_RE.sub(" ", eff_orig)
            new_no_label = _LABEL_ATTR_RE.sub(" ", eff_new)
            orig_idents = {w.lower() for w in _IDENT_RE.findall(orig_no_label)}
            new_idents = {w.lower() for w in _IDENT_RE.findall(new_no_label)}
            added_idents = new_idents - orig_idents

            # 5a: Anti-reversion
            reverted_hits = [w for w in added_idents if w in reverted_old_names]
            if reverted_hits:
                rejected_reasons.append(f"L{actual_ln}: 试图回退已改名旧列 {reverted_hits}，已拦截")
                continue

            # 5b: Enclosing <class> / block whitelist
            enclosing_blks = [
                b for b in stage1_blocks if b["start_line"] <= actual_ln <= b["end_line"]
            ]
            enclosing_blks.sort(key=lambda b: b["end_line"] - b["start_line"])
            enclosing_blk = enclosing_blks[0] if enclosing_blks else None

            block_allowed: Set[str] = set(valid_targets) | set(meta_all_cols) | _SAFE_XML_VOCAB
            if enclosing_blk is not None:
                for an in enclosing_blk.get("attr_names") or []:
                    block_allowed.add(an.lower())
                    for subw in _IDENT_RE.findall(an):
                        block_allowed.add(subw.lower())
                b_s = max(0, enclosing_blk["start_line"] - 1)
                b_e = min(len(stage1_lines), enclosing_blk["end_line"])
                blk_src = "\n".join(stage1_lines[b_s:b_e])
                blk_idents = {w.lower() for w in _IDENT_RE.findall(blk_src)} - reverted_old_names
                block_allowed |= blk_idents
            else:
                w_s = max(0, actual_ln - 15)
                w_e = min(len(stage1_lines), actual_ln + 15)
                win_src = "\n".join(stage1_lines[w_s:w_e])
                block_allowed |= ({w.lower() for w in _IDENT_RE.findall(win_src)} - reverted_old_names)

            unknown_added = [w for w in added_idents if w not in block_allowed]
            if unknown_added:
                rejected_reasons.append(
                    f"L{actual_ln}: 引入台账/当前类/元数据白名单中不存在的未知标识符 {unknown_added}，疑似幻觉已拦截"
                )
                continue

            # 5c: Airtight keyAttributes referential integrity on JBO <class>
            # Inspect the enclosing <class> directly in candidate_xml vs selected_running_xml so
            # value-only edits (e.g. "STALE_KEY" -> "HALLUCINATED_COL") can NEVER bypass validation!
            if profile == "jbo":
                before_cls = _extract_class_key_and_attrs_around_line(selected_running_xml, cand_ln)
                after_cls = _extract_class_key_and_attrs_around_line(candidate_xml, cand_ln)
                before_key_str = before_cls[0] if before_cls is not None else ""
                if after_cls is not None:
                    after_key_str, post_cls_attrs = after_cls
                    if after_key_str != before_key_str or _KEY_ATTR_VAL_RE.search(eff_new):
                        new_keys = [k.strip() for k in after_key_str.split(",") if k.strip()]
                        missing_keys = [k for k in new_keys if k.lower() not in post_cls_attrs]
                        if missing_keys:
                            rejected_reasons.append(
                                f"L{actual_ln}: keyAttributes 幻觉键 {missing_keys} 在当前 `<class>` 的 `<attribute>` 中不存在，已拦截"
                            )
                            continue

            # All 6 gates passed -> accept incrementally!
            if preselect:
                selected_running_xml = candidate_xml
                selected_line_delta += eff_new.count("\n") - eff_orig.count("\n")
            occupied_spans_stage1.append((sp_s, sp_e))

            sch_n, tbl_n, col_n = "", "", ""
            if mref:
                mparts = [p.strip() for p in mref.split(".") if p.strip()]
                if len(mparts) >= 3:
                    sch_n, tbl_n, col_n = mparts[-3], mparts[-2], mparts[-1]
                elif len(mparts) == 2:
                    tbl_n, col_n = mparts[0], mparts[1]
                elif len(mparts) == 1:
                    col_n = mparts[0]

            end_ln = actual_ln + eff_new.count("\n")
            line_ctx = stage1_lines[actual_ln - 1] if 1 <= actual_ln <= len(stage1_lines) else ""
            accepted_llm_patches.append(
                RewritePatch(
                    patch_id=f"xp_llm_{next_seq}",
                    start=sp_s,
                    end=sp_e,
                    line=actual_ln,
                    col=actual_cl,
                    end_line=end_ln,
                    original_text=eff_orig,
                    replacement_text=eff_new,
                    kind=cat,
                    confidence=conf,
                    source="LLM",
                    selected=preselect,
                    schema_name=sch_n,
                    table_name=tbl_n,
                    original_col="",
                    current_col=col_n,
                    risk_level="L1" if cat in ("STALE_KEY_REPAIR", "FUZZY_COL_RENAME", "AMBIGUOUS_TABLE_DISAMBIG") else "L2",
                    reason=f"[AI 手术刀 · {eff_model}] {reason}",
                    line_context=line_ctx,
                    phase=2,
                )
            )
            next_seq += 1

    llm_meta["latency_ms"] = int((time.perf_counter() - t0) * 1000)
    llm_meta["accepted_patches"] = len(accepted_llm_patches)
    llm_meta["rejected_patches"] = len(rejected_reasons)
    llm_meta["rejected_reasons"] = rejected_reasons[:15]
    llm_meta["notes"] = all_notes[:12]

    all_patches = patches + accepted_llm_patches
    all_patches.sort(key=lambda p: (p.line, p.phase, p.start))
    rewritten_xml = apply_patches(original_xml, all_patches)
    diff_text = build_unified_diff(original_xml, rewritten_xml)

    out = dict(det_result)
    out["patches"] = all_patches
    out["rewritten_xml"] = rewritten_xml
    out["unified_diff"] = diff_text
    out["llm_meta"] = llm_meta
    return out
