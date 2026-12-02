"""基于字段变更历史与元数据缓存的确定性 XML 精确 Span 改写与结构健康体检引擎 (Stage 1).

核心设计原则（零 lxml 依赖、0 Token、100% 保留原始 CRLF/缩进/注释/自闭合风格）：
1. 纯标准库 Exact-Span 无损词法扫描：绝不使用 ElementTree.tostring()，原样保留 CRLF、多行折行、Tab、注释、
   处理指令、外部 DOCTYPE 与 CDATA 区间；
2. 多方言自动探测与覆盖 (`auto | jbo | mybatis | generic_xml`)：
   - Amarsoft JBO 实体映射 XML：字段改名（免疫 a↔b 互换与多库冲突）、keyAttributes/briefAttributes 同步、
     原子合并 type/length/scale 补丁（保守无扰动风格）、label 同步、内嵌 SQL（<property name="query|where|orderBy">）桥接、
     以及 7 类结构健康体检（陈旧孤儿主键、重复 class/attribute 仅提示不删、表达式列名、格式瑕疵、编码声明告警、Java 引用提醒）；
   - MyBatis Mapper XML：<resultMap> column/jdbcType 改写 + <select>/<insert>/<update>/<delete>/<sql> 虚拟 SQL ↔ 原始 XML
     精确偏移投影桥接（支持 CDATA 感知实体转义、<where>/<set>/<trim>/<foreach>/#{} 占位与 <include refid> 宿主表作用域）；
   - 通用 XML 兜底（含 Hibernate .hbm.xml 基础映射与任意配置 XML 最小封闭子树定位交由 Stage 2 AI）；
3. 可选「库表元数据漂移比对」模式 (`sync_with_metadata=True`)：直接比对工作区 meta_columns 缓存，
   发现并同步 DBA 线下已贯标表的类型/长度/主键漂移与失踪列。
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from core.platform.dialects import clean_identifier_input
from core.platform.dialects.types import parse_sql_type_spec
from modules.standard_migrator.sql_rewriter import (
    _CLAUSE_STOP_ALIAS,
    ChangeRegistry,
    ColumnChangeMapping,
    RewriteAdvisory,
    RewriteOptions,
    RewritePatch,
    TableChangeSpec,
    _build_line_offsets,
    _get_line_text,
    _offset_to_line_col,
    apply_patches,
    build_unified_diff,
    rewrite_sql_deterministic,
)

# =========================================================================
# 数据结构：工作区元数据索引 & XML 改写配置
# =========================================================================


@dataclass(frozen=True)
class MetaColumnSpec:
    column_name: str
    data_type: str = ""
    normalized_type: str = ""
    column_comment: str = ""
    is_primary_key: bool = False
    ordinal_position: int = 0


@dataclass
class TableMetadataSpec:
    schema_name: str
    table_name: str
    columns: Dict[str, MetaColumnSpec] = field(default_factory=dict)  # col_lower -> MetaColumnSpec
    primary_keys: List[str] = field(default_factory=list)  # ordered column names

    @property
    def fqn(self) -> str:
        return f"{self.schema_name}.{self.table_name}" if self.schema_name else self.table_name


class MetadataIndex:
    """工作区 meta_columns / meta_tables 轻量只读索引（支持多 Schema 消歧、多连接冲突防线与漂移比对）."""

    def __init__(
        self,
        tables: Optional[Sequence[TableMetadataSpec]] = None,
        *,
        conflicting_tables: Optional[Dict[Tuple[str, str], List[str]]] = None,
    ) -> None:
        self.by_schema_table: Dict[Tuple[str, str], TableMetadataSpec] = {}
        self.by_table_only: Dict[str, List[TableMetadataSpec]] = {}
        self.all_column_names: Set[str] = set()
        self.conflicting_tables: Dict[Tuple[str, str], List[str]] = {}
        self.conflicting_by_table: Dict[str, List[Tuple[str, List[str]]]] = {}
        for t in tables or ():
            s_l = (clean_identifier_input(t.schema_name) or "public").lower()
            t_l = (clean_identifier_input(t.table_name) or "").lower()
            if not t_l:
                continue
            self.by_schema_table[(s_l, t_l)] = t
            self.by_table_only.setdefault(t_l, []).append(t)
            for c_l in t.columns:
                self.all_column_names.add(c_l)
        for (s_l, t_l), cids in (conflicting_tables or {}).items():
            key = ((clean_identifier_input(s_l) or "public").lower(), (clean_identifier_input(t_l) or "").lower())
            if not key[1]:
                continue
            norm_cids = sorted({str(c).strip() for c in cids if str(c).strip()})
            self.conflicting_tables[key] = norm_cids
            self.conflicting_by_table.setdefault(key[1], []).append((key[0], norm_cids))

    @property
    def table_count(self) -> int:
        return len(self.by_schema_table) + len(self.conflicting_tables)

    def get_multi_conn_conflict(
        self,
        schema_name: str,
        table_name: str,
        *,
        default_schema: str = "",
    ) -> Optional[Tuple[str, List[str]]]:
        tbl_l = (clean_identifier_input(table_name) or "").lower()
        if not tbl_l:
            return None
        sch_l = (clean_identifier_input(schema_name) or "").lower()
        if sch_l:
            cids = self.conflicting_tables.get((sch_l, tbl_l))
            return (sch_l, cids) if cids else None
        def_l = (clean_identifier_input(default_schema) or "").lower()
        if def_l and (def_l, tbl_l) in self.conflicting_tables:
            return def_l, self.conflicting_tables[(def_l, tbl_l)]
        cands = self.conflicting_by_table.get(tbl_l) or []
        if len(cands) == 1:
            return cands[0]
        if cands and not self.by_table_only.get(tbl_l):
            return cands[0]
        return None

    def resolve_table(
        self,
        schema_name: str,
        table_name: str,
        *,
        default_schema: str = "",
        hint_cols: Optional[Set[str]] = None,
    ) -> Tuple[Optional[TableMetadataSpec], List[TableMetadataSpec]]:
        tbl_l = (clean_identifier_input(table_name) or "").lower()
        if not tbl_l:
            return None, []
        sch_l = (clean_identifier_input(schema_name) or "").lower()
        if sch_l:
            spec = self.by_schema_table.get((sch_l, tbl_l))
            return spec, ([spec] if spec else [])

        cands = self.by_table_only.get(tbl_l) or []
        if not cands:
            return None, []
        if len(cands) == 1:
            return cands[0], cands

        def_l = (clean_identifier_input(default_schema) or "").lower()
        if def_l:
            for c in cands:
                if c.schema_name.lower() == def_l:
                    return c, [c]

        if hint_cols:
            scored: List[Tuple[int, TableMetadataSpec]] = []
            for c in cands:
                overlap = len(hint_cols & set(c.columns.keys()))
                scored.append((overlap, c))
            scored.sort(key=lambda pair: pair[0], reverse=True)
            if scored[0][0] > 0 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
                return scored[0][1], [scored[0][1]]

        return None, cands


@dataclass
class XmlRewriteOptions:
    profile: str = "auto"  # auto | jbo | mybatis | generic_xml
    default_schema: str = ""
    rewrite_types: bool = True
    rewrite_comments: bool = False
    sync_with_metadata: bool = False
    auto_apply_medium_confidence: bool = False
    fix_encoding_declaration: bool = False
    db_type: str = ""


# =========================================================================
# 纯标准库 Exact-Span 无损 XML 词法/结构扫描器
# =========================================================================


@dataclass
class XmlAttr:
    name: str
    raw_value: str
    value: str
    quote: str  # '"' or "'"
    attr_start: int
    attr_end: int
    value_start: int
    value_end: int
    line: int
    col: int


@dataclass
class XmlTextSegment:
    raw: str
    start: int
    end: int
    is_cdata: bool = False


@dataclass
class XmlElement:
    tag: str
    local_tag: str
    attrs: List[XmlAttr]
    attrs_by_name: Dict[str, XmlAttr]
    attrs_by_lower: Dict[str, XmlAttr]
    open_start: int
    open_end: int
    is_self_closing: bool
    close_style: str  # "/>" or " />" or ">"
    close_start: int = -1
    close_end: int = -1
    line: int = 1
    col: int = 1
    parent: Optional["XmlElement"] = None
    children: List["XmlElement"] = field(default_factory=list)
    # Ordered list of ("text", XmlTextSegment) | ("elem", XmlElement) inside body
    nodes: List[Tuple[str, Any]] = field(default_factory=list)

    @property
    def start(self) -> int:
        return self.open_start

    @property
    def end(self) -> int:
        if self.close_end >= 0:
            return self.close_end
        return self.open_end

    def attr_val(self, name: str, default: str = "") -> str:
        a = self.attrs_by_name.get(name) or self.attrs_by_lower.get(name.lower())
        return a.value if a is not None else default

    def get_attr(self, name: str) -> Optional[XmlAttr]:
        return self.attrs_by_name.get(name) or self.attrs_by_lower.get(name.lower())


@dataclass
class XmlScanResult:
    roots: List[XmlElement]
    all_elements: List[XmlElement]
    encoding_decl: str = ""
    encoding_attr: Optional[XmlAttr] = None
    doctype_text: str = ""
    offsets: List[int] = field(default_factory=list)


_XML_ENTITY_RE = re.compile(r"&(amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);")
_XML_DECL_ATTR_RE = re.compile(
    r"""([A-Za-z_][\w:.-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')"""
)
_IDENT_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_EXPR_COL_CHARS_RE = re.compile(r"[()\s+\-*/,]")
_CAMEL_SPLIT_RE1 = re.compile(r"(.)([A-Z][a-z]+)")
_CAMEL_SPLIT_RE2 = re.compile(r"([a-z0-9])([A-Z])")
_MYBATIS_PARAM_RE = re.compile(r"([#$])\{([^{}]+)\}")


def escape_xml_attr(val: str, quote: str = '"') -> str:
    s = str(val)
    s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    if quote == "'":
        s = s.replace("'", "&apos;")
    else:
        s = s.replace('"', "&quot;")
    return s


def escape_xml_text(val: str) -> str:
    s = str(val)
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def unescape_xml_entities_with_map(raw: str) -> Tuple[str, List[Tuple[int, int]]]:
    """解码 XML 实体并返回每个解码字符对应的原始 [raw_start, raw_end) 偏移映射."""
    out_chars: List[str] = []
    pos_map: List[Tuple[int, int]] = []
    i = 0
    n = len(raw)
    while i < n:
        if raw[i] == "&":
            m = _XML_ENTITY_RE.match(raw, i)
            if m:
                decoded = html.unescape(m.group(0))
                end_pos = m.end()
                for ch in decoded:
                    out_chars.append(ch)
                    pos_map.append((i, end_pos))
                i = end_pos
                continue
        out_chars.append(raw[i])
        pos_map.append((i, i + 1))
        i += 1
    return "".join(out_chars), pos_map


def _unescape_xml_simple(raw: str) -> str:
    if "&" not in raw:
        return raw
    return _XML_ENTITY_RE.sub(lambda m: html.unescape(m.group(0)), raw)


def _strip_ns(tag: str) -> str:
    if ":" in tag:
        return tag.split(":", 1)[1]
    return tag


def _skip_doctype(xml_text: str, start: int) -> int:
    """安全跳过 <!DOCTYPE ...>（兼容含内部子集 [...] 与外部 PUBLIC/SYSTEM）."""
    n = len(xml_text)
    i = start + 2  # after '<!'
    in_quote: Optional[str] = None
    bracket_depth = 0
    while i < n:
        ch = xml_text[i]
        if in_quote:
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ('"', "'"):
            in_quote = ch
            i += 1
            continue
        if ch == "[":
            bracket_depth += 1
            i += 1
            continue
        if ch == "]" and bracket_depth > 0:
            bracket_depth -= 1
            i += 1
            continue
        if ch == ">" and bracket_depth == 0:
            return i + 1
        i += 1
    return n


def scan_xml_structure(xml_text: str) -> XmlScanResult:
    """精确 Span 容错 XML 扫描器：原样记录每个标签、属性、注释跳过与 CDATA 区间."""
    offsets = _build_line_offsets(xml_text)
    roots: List[XmlElement] = []
    all_elements: List[XmlElement] = []
    stack: List[XmlElement] = []
    encoding_decl = ""
    encoding_attr: Optional[XmlAttr] = None
    doctype_text = ""

    n = len(xml_text)
    i = 0
    text_buf_start = 0

    def _flush_text(end_pos: int) -> None:
        if end_pos > text_buf_start and stack:
            seg = XmlTextSegment(
                raw=xml_text[text_buf_start:end_pos],
                start=text_buf_start,
                end=end_pos,
                is_cdata=False,
            )
            stack[-1].nodes.append(("text", seg))

    while i < n:
        lt = xml_text.find("<", i)
        if lt == -1:
            _flush_text(n)
            break

        _flush_text(lt)
        i = lt

        # 1. Comment <!-- ... -->
        if xml_text.startswith("<!--", i):
            end_c = xml_text.find("-->", i + 4)
            i = n if end_c == -1 else end_c + 3
            text_buf_start = i
            continue

        # 2. CDATA <![CDATA[ ... ]]>
        if xml_text.startswith("<![CDATA[", i):
            end_cd = xml_text.find("]]>", i + 9)
            inner_start = i + 9
            if end_cd == -1:
                inner_end = n
                next_i = n
            else:
                inner_end = end_cd
                next_i = end_cd + 3
            if stack:
                seg = XmlTextSegment(
                    raw=xml_text[inner_start:inner_end],
                    start=inner_start,
                    end=inner_end,
                    is_cdata=True,
                )
                stack[-1].nodes.append(("text", seg))
            i = next_i
            text_buf_start = i
            continue

        # 3. Processing instruction <?...?> (including <?xml ...?>)
        if xml_text.startswith("<?", i):
            end_pi = xml_text.find("?>", i + 2)
            pi_end = n if end_pi == -1 else end_pi + 2
            pi_body = xml_text[i + 2 : (n if end_pi == -1 else end_pi)]
            if pi_body[:3].lower() == "xml" and (len(pi_body) == 3 or pi_body[3].isspace()):
                for m in _XML_DECL_ATTR_RE.finditer(pi_body, 3):
                    aname = m.group(1)
                    if aname.lower() == "encoding":
                        q = '"' if m.group(2) is not None else "'"
                        raw_v = m.group(2) if m.group(2) is not None else (m.group(3) or "")
                        a_s = i + 2 + m.start()
                        a_e = i + 2 + m.end()
                        v_s = i + 2 + (m.start(2) if m.group(2) is not None else m.start(3))
                        v_e = i + 2 + (m.end(2) if m.group(2) is not None else m.end(3))
                        ln, cl = _offset_to_line_col(offsets, a_s)
                        encoding_decl = raw_v.strip()
                        encoding_attr = XmlAttr(
                            name=aname,
                            raw_value=raw_v,
                            value=raw_v,
                            quote=q,
                            attr_start=a_s,
                            attr_end=a_e,
                            value_start=v_s,
                            value_end=v_e,
                            line=ln,
                            col=cl,
                        )
            i = pi_end
            text_buf_start = i
            continue

        # 4. DOCTYPE / other declarations <! ... >
        if xml_text.startswith("<!", i):
            end_dt = _skip_doctype(xml_text, i)
            if xml_text[i : i + 9].upper() == "<!DOCTYPE":
                doctype_text = xml_text[i:end_dt]
            i = end_dt
            text_buf_start = i
            continue

        # 5. Closing tag </tag>
        if xml_text.startswith("</", i):
            gt = xml_text.find(">", i + 2)
            close_end = n if gt == -1 else gt + 1
            raw_close_name = xml_text[i + 2 : (n if gt == -1 else gt)].strip()
            close_local = _strip_ns(raw_close_name)
            # Pop matching element from stack (prefer exact tag match, then tolerant case-insensitive local_tag)
            match_idx = -1
            for s_idx in range(len(stack) - 1, -1, -1):
                if stack[s_idx].tag == raw_close_name:
                    match_idx = s_idx
                    break
            if match_idx == -1:
                for s_idx in range(len(stack) - 1, -1, -1):
                    if stack[s_idx].local_tag.lower() == close_local.lower():
                        match_idx = s_idx
                        break
            if match_idx != -1:
                while len(stack) - 1 > match_idx:
                    dangling = stack.pop()
                    dangling.close_start = i
                    dangling.close_end = i
                elem = stack.pop()
                elem.close_start = i
                elem.close_end = close_end
            i = close_end
            text_buf_start = i
            continue

        # 6. Opening / self-closing tag <tag ...>
        j = i + 1
        if j >= n or not (xml_text[j].isalpha() or xml_text[j] in ("_", ":")):
            # Not a valid XML tag start (e.g. unescaped '<' in text); advance by 1
            if stack:
                stack[-1].nodes.append(("text", XmlTextSegment(raw="<", start=i, end=i + 1, is_cdata=False)))
            i += 1
            text_buf_start = i
            continue

        tag_start = j
        while j < n and (xml_text[j].isalnum() or xml_text[j] in ("_", "-", ".", ":")):
            j += 1
        tag_name = xml_text[tag_start:j]

        attrs: List[XmlAttr] = []
        attrs_by_name: Dict[str, XmlAttr] = {}
        attrs_by_lower: Dict[str, XmlAttr] = {}
        is_self_closing = False
        close_style = ">"

        while j < n:
            while j < n and xml_text[j].isspace():
                j += 1
            if j >= n:
                break
            if xml_text[j] == ">":
                j += 1
                close_style = ">"
                break
            if xml_text[j] == "/" and j + 1 < n and xml_text[j + 1] == ">":
                is_self_closing = True
                close_style = " />" if (j > i and xml_text[j - 1].isspace()) else "/>"
                j += 2
                break

            # Parse attribute name
            a_start = j
            while j < n and (xml_text[j].isalnum() or xml_text[j] in ("_", "-", ".", ":")):
                j += 1
            if j == a_start:
                j += 1
                continue
            a_name = xml_text[a_start:j]
            while j < n and xml_text[j].isspace():
                j += 1
            if j < n and xml_text[j] == "=":
                j += 1
                while j < n and xml_text[j].isspace():
                    j += 1
                if j < n and xml_text[j] in ('"', "'"):
                    q = xml_text[j]
                    v_start = j + 1
                    v_end = xml_text.find(q, v_start)
                    if v_end == -1:
                        v_end = n
                        j = n
                    else:
                        j = v_end + 1
                    a_end = j
                    raw_val = xml_text[v_start:v_end]
                    ln, cl = _offset_to_line_col(offsets, a_start)
                    attr_obj = XmlAttr(
                        name=a_name,
                        raw_value=raw_val,
                        value=_unescape_xml_simple(raw_val),
                        quote=q,
                        attr_start=a_start,
                        attr_end=a_end,
                        value_start=v_start,
                        value_end=v_end,
                        line=ln,
                        col=cl,
                    )
                    attrs.append(attr_obj)
                    attrs_by_name[a_name] = attr_obj
                    attrs_by_lower[a_name.lower()] = attr_obj
                else:
                    # Unquoted fallback
                    v_start = j
                    while j < n and not xml_text[j].isspace() and xml_text[j] not in (">", "/"):
                        j += 1
                    v_end = j
                    raw_val = xml_text[v_start:v_end]
                    ln, cl = _offset_to_line_col(offsets, a_start)
                    attr_obj = XmlAttr(
                        name=a_name,
                        raw_value=raw_val,
                        value=_unescape_xml_simple(raw_val),
                        quote='"',
                        attr_start=a_start,
                        attr_end=v_end,
                        value_start=v_start,
                        value_end=v_end,
                        line=ln,
                        col=cl,
                    )
                    attrs.append(attr_obj)
                    attrs_by_name[a_name] = attr_obj
                    attrs_by_lower[a_name.lower()] = attr_obj

        open_end = j
        e_ln, e_cl = _offset_to_line_col(offsets, i)
        elem = XmlElement(
            tag=tag_name,
            local_tag=_strip_ns(tag_name),
            attrs=attrs,
            attrs_by_name=attrs_by_name,
            attrs_by_lower=attrs_by_lower,
            open_start=i,
            open_end=open_end,
            is_self_closing=is_self_closing,
            close_style=close_style,
            close_start=open_end if is_self_closing else -1,
            close_end=open_end if is_self_closing else -1,
            line=e_ln,
            col=e_cl,
            parent=stack[-1] if stack else None,
        )
        all_elements.append(elem)
        if stack:
            stack[-1].children.append(elem)
            stack[-1].nodes.append(("elem", elem))
        else:
            roots.append(elem)

        if not is_self_closing:
            stack.append(elem)

        i = open_end
        text_buf_start = i

    return XmlScanResult(
        roots=roots,
        all_elements=all_elements,
        encoding_decl=encoding_decl,
        encoding_attr=encoding_attr,
        doctype_text=doctype_text,
        offsets=offsets,
    )


# =========================================================================
# Profile 探测 & 命名/类型映射辅助函数
# =========================================================================


def detect_xml_profile(scan: XmlScanResult, requested_profile: str = "auto") -> str:
    req = (requested_profile or "auto").strip().lower()
    if req in ("jbo", "mybatis", "generic_xml"):
        return req

    tag_set = {e.local_tag.lower() for e in scan.all_elements}
    root_tags = {r.local_tag.lower() for r in scan.roots}

    if "jbo" in root_tags or "jbo" in tag_set:
        return "jbo"
    if "mapper" in root_tags or "sqlmap" in root_tags:
        return "mybatis"
    if scan.doctype_text and re.search(r"(?i)\b(?:mapper|sqlMap)\b", scan.doctype_text):
        return "mybatis"
    if "class" in tag_set and ("attributes" in tag_set or "attribute" in tag_set):
        # Verify JBO style (not Hibernate <hibernate-mapping>)
        if "hibernate-mapping" not in root_tags:
            for e in scan.all_elements:
                if e.local_tag.lower() == "class" and (
                    e.get_attr("keyAttributes") is not None
                    or any(c.local_tag.lower() in ("attributes", "manager") for c in e.children)
                ):
                    return "jbo"
    if any(t in tag_set for t in ("resultmap", "select", "insert", "update", "delete")) and (
        "mapper" in tag_set or "sqlmap" in tag_set or "resultmap" in tag_set
    ):
        return "mybatis"
    return "generic_xml"


def _camel_to_snake(name: str) -> str:
    s1 = _CAMEL_SPLIT_RE1.sub(r"\1_\2", name)
    return _CAMEL_SPLIT_RE2.sub(r"\1_\2", s1).lower()


def _detect_class_case_majority(attr_names: Sequence[str]) -> str:
    """统计单个 <class> 中字段命名风格多数派：UPPER / LOWER / MIXED."""
    up = 0
    lo = 0
    for nm in attr_names:
        letters = [c for c in nm if c.isalpha()]
        if not letters:
            continue
        if all(c.isupper() for c in letters):
            up += 1
        elif all(c.islower() for c in letters):
            lo += 1
    if up >= lo and up > 0:
        return "UPPER"
    if lo > up:
        return "LOWER"
    return "UPPER"


def format_jbo_col_name(old_attr_name: str, new_col_name: str, class_majority: str = "UPPER") -> str:
    """按单字段原大小写风格优先 + 类多数风格兜底格式化新列名，绝不剥离下划线."""
    target = clean_identifier_input(new_col_name) or new_col_name.strip()
    if not target:
        return old_attr_name
    old = (old_attr_name or "").strip()
    letters = [c for c in old if c.isalpha()]
    has_underscore = "_" in target

    if letters:
        is_all_upper = all(c.isupper() for c in letters)
        is_all_lower = all(c.islower() for c in letters)
        if is_all_upper:
            return target.upper()
        if is_all_lower:
            if has_underscore:
                # lower_snake preserves lower_snake; bare lowercase without '_' falls back to class majority (UPPER_SNAKE default)
                if "_" in old:
                    return target.lower()
                return target.lower() if class_majority == "LOWER" else target.upper()
            return target.lower()
        # Mixed / camelCase (e.g. orgId) -> standard names containing '_' default to UPPER_SNAKE
        if has_underscore:
            return target.upper()
        return target.upper() if class_majority == "UPPER" else target

    return target.upper() if class_majority == "UPPER" else target.lower()


def _normalize_jbo_type_name(raw_type: str) -> str:
    t = (raw_type or "").strip().upper()
    if t in ("VARCHAR", "VARCHAR2", "CHAR", "TEXT", "CLOB", "STRING"):
        return "STRING"
    if t in ("NUMERIC", "DECIMAL", "NUMBER"):
        return "DECIMAL"
    if t in ("INT", "INTEGER", "SMALLINT", "TINYINT"):
        return "INT"
    if t in ("LONG", "BIGINT"):
        return "LONG"
    if t in ("DOUBLE", "FLOAT", "REAL"):
        return "DOUBLE"
    if t == "DATE":
        return "DATE"
    if t in ("DATETIME", "TIMESTAMP"):
        return "DATETIME"
    if t in ("BOOL", "BOOLEAN"):
        return "BOOLEAN"
    return t


def compute_conservative_jbo_type_spec(
    target_sql_type: str,
    *,
    cur_type: str,
    cur_length: Optional[str],
    cur_scale: Optional[str],
    db_type: str = "",
) -> Tuple[Optional[str], Optional[str], Optional[str], bool, str]:
    """按保守无扰动策略，将 SQL 目标类型映射为 JBO (type, length, scale, needs_llm_style, style_note).

    规则（用户确认「不需要强制统一」）：
    - DECIMAL: 仅 S > 0 或原标签已有 scale 时才输出 scale；
    - DATE / DATETIME / INT / LONG / DOUBLE: 同类型族保留原非空合法 length，避免制造无意义 Diff；
    - BOOL / JSON / BINARY: 标记 needs_llm_style=True 供 Stage 2 适配。
    """
    spec = parse_sql_type_spec(target_sql_type, db_type=db_type)
    if spec.get("empty") or spec.get("family") == "UNKNOWN":
        return None, None, None, False, ""

    cur_t_norm = _normalize_jbo_type_name(cur_type)
    cur_len_clean = (cur_length or "").strip() if cur_length is not None else None
    cur_len_is_num = bool(cur_len_clean and cur_len_clean.isdigit())
    cur_scale_clean = (cur_scale or "").strip() if cur_scale is not None else None
    has_existing_scale = cur_scale is not None

    fam = spec["family"]
    sub = spec["sub"]

    if fam == "STRING":
        if spec.get("unbounded"):
            # CLOB/TEXT: preserve existing large length (>= 4000) if already STRING
            if cur_t_norm == "STRING" and cur_len_is_num and int(cur_len_clean) >= 4000:
                return "STRING", cur_len_clean, None, False, ""
            return "STRING", "2147483647", None, False, ""
        char_len = spec.get("char_len")
        tgt_len = str(char_len) if char_len is not None else (cur_len_clean if cur_len_is_num else None)
        return "STRING", tgt_len, None, False, ""

    if fam == "NUMERIC":
        if sub == "DECIMAL":
            prec = spec.get("precision")
            sc = spec.get("scale")
            tgt_len = str(prec) if prec is not None else (cur_len_clean if cur_len_is_num else None)
            if sc is not None and sc > 0:
                tgt_scale: Optional[str] = str(sc)
            elif has_existing_scale:
                tgt_scale = str(sc if sc is not None else 0)
            else:
                tgt_scale = None
            return "DECIMAL", tgt_len, tgt_scale, False, ""

        if sub == "INT":
            bits = spec.get("bits") or 32
            if bits >= 64:
                tgt_type = "LONG"
                # Conservative: keep existing valid length if already LONG (except anomalous > 20)
                if cur_t_norm == "LONG" and cur_len_is_num and 1 <= int(cur_len_clean) <= 20:
                    tgt_len = cur_len_clean
                else:
                    tgt_len = "19"
                return tgt_type, tgt_len, None, False, ""
            tgt_type = "INT"
            if cur_t_norm == "INT" and cur_len_is_num and 1 <= int(cur_len_clean) <= 20:
                tgt_len = cur_len_clean
            else:
                tgt_len = "10"
            return tgt_type, tgt_len, None, False, ""

        if sub == "FLOAT":
            if cur_t_norm == "DOUBLE":
                tgt_len = cur_len_clean if cur_len_is_num else None
                tgt_sc = cur_scale_clean if (has_existing_scale and cur_scale_clean and cur_scale_clean.isdigit()) else None
                return "DOUBLE", tgt_len, tgt_sc, False, ""
            return "DOUBLE", None, None, False, ""

    if fam == "TEMPORAL":
        if sub == "DATE":
            if cur_t_norm == "DATE":
                # Conservative: preserve existing DATE length (10, 20, or omitted)
                tgt_len = cur_len_clean if cur_len_is_num else None
                return "DATE", tgt_len, None, False, ""
            return "DATE", "10", None, False, ""

        if sub == "TIMESTAMP":
            if cur_t_norm == "DATETIME":
                tgt_len = cur_len_clean if cur_len_is_num else None
                return "DATETIME", tgt_len, None, False, ""
            frac = spec.get("frac")
            if frac == 0:
                tgt_len = "19"
            elif isinstance(frac, int) and frac > 0:
                tgt_len = str(20 + frac)
            else:
                tgt_len = "26"
            return "DATETIME", tgt_len, None, False, ""

        if sub == "TIME":
            return "STRING", "8", None, False, ""

        if sub == "YEAR":
            return "INT", "4", None, False, ""

    if fam in ("BOOL", "JSON", "BINARY"):
        return (
            None,
            None,
            None,
            True,
            f"目标类型 `{target_sql_type}` ({fam}) 在 JBO XML 中存在多种工程映射风格（如 STRING(1)/BOOLEAN/CLOB），建议 AI 或人工确认",
        )

    return None, None, None, False, ""


def compute_mybatis_jdbc_type(target_sql_type: str, db_type: str = "") -> Optional[str]:
    spec = parse_sql_type_spec(target_sql_type, db_type=db_type)
    if spec.get("empty") or spec.get("family") == "UNKNOWN":
        return None
    fam = spec["family"]
    sub = spec["sub"]
    if fam == "STRING":
        if sub == "CHAR":
            return "CHAR"
        if spec.get("unbounded"):
            return "CLOB"
        return "VARCHAR"
    if fam == "NUMERIC":
        if sub == "DECIMAL":
            return "DECIMAL"
        if sub == "INT":
            bits = spec.get("bits") or 32
            if bits >= 64:
                return "BIGINT"
            if bits <= 16:
                return "SMALLINT"
            return "INTEGER"
        if sub == "FLOAT":
            return "DOUBLE"
    if fam == "TEMPORAL":
        if sub == "DATE":
            return "DATE"
        if sub == "TIME":
            return "TIME"
        return "TIMESTAMP"
    if fam == "BOOL":
        return "BOOLEAN"
    if fam == "BINARY":
        return "BLOB"
    if fam == "JSON":
        return "VARCHAR"
    return None


def _build_atomic_jbo_type_patches(
    xml_text: str,
    elem: XmlElement,
    *,
    tgt_type: str,
    tgt_length: Optional[str],
    tgt_scale: Optional[str],
) -> List[Tuple[int, int, str, str]]:
    """构造 JBO `type / length / scale` 替换补丁：相邻时合并为单条原子补丁，存在穿插属性时分组非重叠替换绝不吞噬 name/label."""
    type_attr = elem.get_attr("type")
    len_attr = elem.get_attr("length")
    scale_attr = elem.get_attr("scale")

    cur_type_raw = type_attr.value if type_attr else ""
    cur_len_raw = len_attr.value if len_attr else None
    cur_scale_raw = scale_attr.value if scale_attr else None

    cur_type_ok = cur_type_raw.upper() == tgt_type.upper()
    cur_len_ok = (
        (cur_len_raw is None and tgt_length is None)
        or (cur_len_raw is not None and tgt_length is not None and cur_len_raw.strip() == tgt_length)
    )
    cur_scale_ok = (
        (cur_scale_raw is None and tgt_scale is None)
        or (cur_scale_raw is not None and tgt_scale is not None and cur_scale_raw.strip() == tgt_scale)
    )
    if cur_type_ok and cur_len_ok and cur_scale_ok:
        return []

    quote = type_attr.quote if type_attr else (len_attr.quote if len_attr else '"')

    # Case 1: None of type/length/scale exists -> insert before closing delimiter
    present_type_attrs = [a for a in (type_attr, len_attr, scale_attr) if a is not None]
    if not present_type_attrs:
        parts = [f"type={quote}{tgt_type}{quote}"]
        if tgt_length is not None:
            parts.append(f"length={quote}{tgt_length}{quote}")
        if tgt_scale is not None:
            parts.append(f"scale={quote}{tgt_scale}{quote}")
        insert_str = " " + " ".join(parts)
        if elem.is_self_closing:
            ins_pos = elem.open_end - len(elem.close_style)
        else:
            ins_pos = elem.open_end - 1
        return [(ins_pos, ins_pos, "", insert_str)]

    # Sort present type attrs by position in tag
    present_sorted = sorted(present_type_attrs, key=lambda a: a.attr_start)
    span_start = present_sorted[0].attr_start
    span_end = present_sorted[-1].attr_end

    # Check whether any non-type attribute sits between span_start and span_end
    intervening = [
        a for a in elem.attrs
        if a.attr_start > span_start
        and a.attr_end < span_end
        and a.name.lower() not in ("type", "length", "scale")
    ]

    if not intervening:
        orig_span_text = xml_text[span_start:span_end]
        # Preserve original inter-attribute whitespace/newline indentation where possible
        sep_after_type = " "
        if type_attr and len_attr and len_attr.attr_start > type_attr.attr_end:
            sep_after_type = xml_text[type_attr.attr_end : len_attr.attr_start]
        elif type_attr and scale_attr and scale_attr.attr_start > type_attr.attr_end:
            sep_after_type = xml_text[type_attr.attr_end : scale_attr.attr_start]

        sep_after_len = " "
        if len_attr and scale_attr and scale_attr.attr_start > len_attr.attr_end:
            sep_after_len = xml_text[len_attr.attr_end : scale_attr.attr_start]

        out_parts: List[str] = [f"type={quote}{tgt_type}{quote}"]
        if tgt_length is not None:
            out_parts.append(sep_after_type)
            out_parts.append(f"length={quote}{tgt_length}{quote}")
            if tgt_scale is not None:
                out_parts.append(sep_after_len)
                out_parts.append(f"scale={quote}{tgt_scale}{quote}")
        elif tgt_scale is not None:
            out_parts.append(sep_after_type)
            out_parts.append(f"scale={quote}{tgt_scale}{quote}")

        new_span_text = "".join(out_parts)
        if new_span_text == orig_span_text:
            return []
        return [(span_start, span_end, orig_span_text, new_span_text)]

    # Intervening non-type attributes exist (e.g. type="..." name="OLD_COL" length="10"):
    # Group type/length/scale into maximal contiguous runs so we NEVER span across or clobber name/label!
    runs: List[List[XmlAttr]] = []
    for attr in present_sorted:
        if not runs:
            runs.append([attr])
            continue
        prev = runs[-1][-1]
        has_between = any(
            a.attr_start > prev.attr_end and a.attr_end < attr.attr_start
            for a in elem.attrs
        )
        if has_between:
            runs.append([attr])
        else:
            runs[-1].append(attr)

    missing_prepend: List[str] = []
    if type_attr is None:
        missing_prepend.append(f"type={quote}{tgt_type}{quote}")
    missing_append: List[str] = []
    if len_attr is None and tgt_length is not None:
        missing_append.append(f"length={quote}{tgt_length}{quote}")
    if scale_attr is None and tgt_scale is not None:
        missing_append.append(f"scale={quote}{tgt_scale}{quote}")

    tag_name_end = elem.open_start + 1 + len(elem.tag)
    result_patches: List[Tuple[int, int, str, str]] = []
    for run_idx, run in enumerate(runs):
        r_start = run[0].attr_start
        r_end = run[-1].attr_end
        orig_run = xml_text[r_start:r_end]

        kept: List[Tuple[XmlAttr, str]] = []
        for a in run:
            al = a.name.lower()
            if al == "type":
                kept.append((a, f"type={a.quote}{tgt_type}{a.quote}"))
            elif al == "length":
                if tgt_length is not None:
                    kept.append((a, f"length={a.quote}{tgt_length}{a.quote}"))
            elif al == "scale":
                if tgt_scale is not None:
                    kept.append((a, f"scale={a.quote}{tgt_scale}{a.quote}"))

        pieces: List[str] = []
        if run_idx == 0 and missing_prepend:
            pieces.extend(missing_prepend)
        for k_idx, (ka, k_txt) in enumerate(kept):
            if pieces:
                if k_idx > 0:
                    prev_a = kept[k_idx - 1][0]
                    sep = xml_text[prev_a.attr_end : ka.attr_start]
                    # Only reuse verbatim separator if no removed attribute sat between them
                    if prev_a.attr_end <= ka.attr_start and all(
                        not (prev_a.attr_end < other.attr_start and other.attr_end < ka.attr_start)
                        for other in run
                    ):
                        pieces.append(sep)
                    else:
                        pieces.append(" ")
                else:
                    pieces.append(" ")
            pieces.append(k_txt)
        if run_idx == len(runs) - 1 and missing_append:
            for mp in missing_append:
                if pieces:
                    pieces.append(" ")
                pieces.append(mp)

        new_run = "".join(pieces)
        if not new_run:
            # Pure deletion of detached length/scale: also consume preceding horizontal spaces so no double space remains
            del_start = r_start
            while del_start > tag_name_end and xml_text[del_start - 1] in (" ", "\t"):
                del_start -= 1
            orig_del = xml_text[del_start:r_end]
            if orig_del:
                result_patches.append((del_start, r_end, orig_del, ""))
        elif new_run != orig_run:
            result_patches.append((r_start, r_end, orig_run, new_run))

    return result_patches


# =========================================================================
# 表归属消歧 & 列映射索引构建（免疫 a↔b 互换）
# =========================================================================


def _build_current_col_lookup(
    registry: ChangeRegistry,
) -> Dict[Tuple[str, str], Dict[str, ColumnChangeMapping]]:
    """为每张表单独建立 current_col_lower -> ColumnChangeMapping 索引（独立于 rename_map，避免列互换覆盖）."""
    out: Dict[Tuple[str, str], Dict[str, ColumnChangeMapping]] = {}
    for m in registry.mappings:
        sch_l = (clean_identifier_input(m.schema_name) or "public").lower()
        tbl_l = (clean_identifier_input(m.table_name) or "").lower()
        curr_l = (clean_identifier_input(m.current_col_name) or "").lower()
        if tbl_l and curr_l:
            out.setdefault((sch_l, tbl_l), {})[curr_l] = m
    return out


def _resolve_xml_table_spec(
    raw_table_ref: str,
    *,
    registry: ChangeRegistry,
    metadata_index: Optional[MetadataIndex],
    default_schema: str,
    hint_cols: Set[str],
) -> Tuple[Optional[TableChangeSpec], List[TableChangeSpec], str, str]:
    """按 显式 schema.table -> default_schema -> 单候选 -> 列重合度 依次解析表映射."""
    ref = (raw_table_ref or "").strip()
    if not ref:
        return None, [], "", ""
    if "." in ref:
        parts = ref.split(".", 1)
        sch = clean_identifier_input(parts[0])
        tbl = clean_identifier_input(parts[1])
    else:
        sch = ""
        tbl = clean_identifier_input(ref)
    if not tbl:
        return None, [], sch, ""

    spec, cands = registry.resolve_table(sch, tbl, default_schema=default_schema)
    if spec is not None or not cands:
        return spec, cands, sch, tbl

    # Multiple schema candidates: disambiguate by column-set overlap (changelog + metadata)
    if hint_cols:
        scored: List[Tuple[int, TableChangeSpec]] = []
        for c in cands:
            c_sch_l = c.schema_name.lower()
            c_tbl_l = c.table_name.lower()
            known_cols: Set[str] = set(c.all_map.keys()) | set(c.live_current_cols)
            known_cols |= registry.metadata_cols.get((c_sch_l, c_tbl_l), set())
            if metadata_index is not None:
                ms = metadata_index.by_schema_table.get((c_sch_l, c_tbl_l))
                if ms is not None:
                    known_cols |= set(ms.columns.keys())
            scored.append((len(hint_cols & known_cols), c))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        if scored[0][0] > 0 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
            return scored[0][1], [scored[0][1]], sch, tbl

    return None, cands, sch, tbl


# =========================================================================
# 虚拟 SQL ↔ 原始 XML 精确偏移投影器（复用于 JBO 内嵌 SQL 与 MyBatis）
# =========================================================================


class _VirtualSqlBuilder:
    """构造虚拟 SQL 同时记录每个字符到原始 XML 偏移的精确投影表."""

    def __init__(self) -> None:
        self.chunks: List[str] = []
        # per virtual char: (kind: "XML_TEXT"|"XML_ATTR"|"XML_CDATA"|"SYNTH", raw_start, raw_end, quote_char)
        self.char_map: List[Tuple[str, int, int, str]] = []
        self._param_seq = 0
        self.has_dynamic_dollar = False
        self.has_complex_dynamic = False

    def append_synth(self, text: str) -> None:
        if not text:
            return
        self.chunks.append(text)
        self.char_map.extend([("SYNTH", -1, -1, "")] * len(text))

    def append_xml_raw(
        self,
        raw_text: str,
        raw_base_offset: int,
        *,
        kind: str = "XML_TEXT",  # XML_TEXT | XML_ATTR | XML_CDATA
        quote: str = '"',
        replace_mybatis_params: bool = False,
        jbo_alias_table_fqn: str = "",
        jbo_leading_from_alias: bool = False,
    ) -> None:
        if not raw_text:
            return
        if kind == "XML_CDATA":
            decoded = raw_text
            rel_map = [(idx, idx + 1) for idx in range(len(raw_text))]
        else:
            decoded, rel_map = unescape_xml_entities_with_map(raw_text)

        # Optionally replace MyBatis #{...} / ${...} with safe synthetic placeholders
        if replace_mybatis_params and ("#{" in decoded or "${" in decoded):
            pos = 0
            for m in _MYBATIS_PARAM_RE.finditer(decoded):
                if m.start() > pos:
                    self._emit_decoded_slice(
                        decoded[pos : m.start()],
                        rel_map[pos : m.start()],
                        raw_base_offset,
                        kind,
                        quote,
                        jbo_alias_table_fqn=jbo_alias_table_fqn,
                        jbo_leading_from_alias=(jbo_leading_from_alias and pos == 0),
                    )
                prefix = m.group(1)
                if prefix == "$":
                    self.has_dynamic_dollar = True
                    self.append_synth(f" __mb_dyn_{self._param_seq}__ ")
                else:
                    self.append_synth(f" __mb_param_{self._param_seq}__ ")
                self._param_seq += 1
                pos = m.end()
            if pos < len(decoded):
                self._emit_decoded_slice(
                    decoded[pos:],
                    rel_map[pos:],
                    raw_base_offset,
                    kind,
                    quote,
                    jbo_alias_table_fqn=jbo_alias_table_fqn,
                    jbo_leading_from_alias=False,
                )
            return

        self._emit_decoded_slice(
            decoded,
            rel_map,
            raw_base_offset,
            kind,
            quote,
            jbo_alias_table_fqn=jbo_alias_table_fqn,
            jbo_leading_from_alias=jbo_leading_from_alias,
        )

    def _emit_decoded_slice(
        self,
        decoded: str,
        rel_map: List[Tuple[int, int]],
        raw_base_offset: int,
        kind: str,
        quote: str,
        *,
        jbo_alias_table_fqn: str = "",
        jbo_leading_from_alias: bool = False,
    ) -> None:
        # Handle Amarsoft JBO `FROM O` / `JOIN O` (and leading `O` in <property name="from" value="O LEFT JOIN ..."/>)
        if jbo_alias_table_fqn:
            lead_m = (
                re.match(r"(?i)^(\s*)(O)(\b)", decoded)
                if jbo_leading_from_alias
                else None
            )
            has_inline_o = bool(re.search(r"(?i)\b(?:FROM|JOIN)\s+O\b", decoded))
            if lead_m or has_inline_o:
                pos = 0
                if lead_m:
                    for idx in range(0, lead_m.start(2)):
                        rs, re_ = rel_map[idx]
                        self.chunks.append(decoded[idx])
                        self.char_map.append((kind, raw_base_offset + rs, raw_base_offset + re_, quote))
                    self.append_synth(f"{jbo_alias_table_fqn} O")
                    pos = lead_m.end(2)
                for m in re.finditer(r"(?i)(\b(?:FROM|JOIN)\s+)(O)(\b)", decoded, pos):
                    if m.start(2) > pos:
                        for idx in range(pos, m.start(2)):
                            rs, re_ = rel_map[idx]
                            self.chunks.append(decoded[idx])
                            self.char_map.append((kind, raw_base_offset + rs, raw_base_offset + re_, quote))
                    self.append_synth(f"{jbo_alias_table_fqn} O")
                    pos = m.end(2)
                for idx in range(pos, len(decoded)):
                    rs, re_ = rel_map[idx]
                    self.chunks.append(decoded[idx])
                    self.char_map.append((kind, raw_base_offset + rs, raw_base_offset + re_, quote))
                return

        self.chunks.append(decoded)
        for rs, re_ in rel_map:
            self.char_map.append((kind, raw_base_offset + rs, raw_base_offset + re_, quote))

    def build(self) -> str:
        return "".join(self.chunks)

    def project_span(self, v_start: int, v_end: int) -> Optional[Tuple[int, int, str, str]]:
        """将虚拟 SQL 区间 [v_start, v_end) 映射回原始 XML (raw_start, raw_end, kind, quote)；若跨 SYNTH 则返回 None."""
        if v_start < 0 or v_end > len(self.char_map) or v_start > v_end:
            return None
        if v_start == v_end:
            # Zero-width insertion: anchor at adjacent non-SYNTH char
            if v_start > 0 and self.char_map[v_start - 1][0] != "SYNTH":
                k, _, re_, q = self.char_map[v_start - 1]
                return re_, re_, k, q
            if v_start < len(self.char_map) and self.char_map[v_start][0] != "SYNTH":
                k, rs, _, q = self.char_map[v_start]
                return rs, rs, k, q
            return None

        first_kind, raw_s, _, quote = self.char_map[v_start]
        if first_kind == "SYNTH":
            return None
        raw_e = self.char_map[v_start][2]
        for idx in range(v_start + 1, v_end):
            k, rs, re_, _ = self.char_map[idx]
            if k != first_kind or rs < raw_e:
                return None
            # Allow contiguous original chars (no skipped XML tags inside a single patch span)
            if rs != raw_e:
                return None
            raw_e = re_
        return raw_s, raw_e, first_kind, quote

    def first_raw_pos_near(self, v_pos: int) -> int:
        if not self.char_map:
            return 0
        clamped = max(0, min(len(self.char_map) - 1, v_pos))
        for delta in range(0, len(self.char_map)):
            for idx in (clamped + delta, clamped - delta):
                if 0 <= idx < len(self.char_map) and self.char_map[idx][0] != "SYNTH":
                    return self.char_map[idx][1]
        return 0


def _format_sql_replacement_for_xml(text: str, kind: str, quote: str) -> str:
    if kind == "XML_CDATA":
        return text
    if kind == "XML_ATTR":
        return escape_xml_attr(text, quote=quote)
    return escape_xml_text(text)


def _bridge_embedded_sql(
    *,
    xml_text: str,
    offsets: List[int],
    lines: List[str],
    builder: _VirtualSqlBuilder,
    registry: ChangeRegistry,
    options: XmlRewriteOptions,
    patch_prefix: str,
    next_patch_seq: List[int],
    next_adv_seq: List[int],
    patches_out: List[RewritePatch],
    advisories_out: List[RewriteAdvisory],
    touched_tables_out: Set[str],
    fallback_line: int,
    fallback_col: int,
    fallback_start: int,
    fallback_end: int,
) -> List[str]:
    """将虚拟 SQL 送入 rewrite_sql_deterministic 并把补丁/预警精确投影回原始 XML."""
    vsql = builder.build()
    if not vsql.strip():
        return []

    sql_opts = RewriteOptions(
        default_schema=options.default_schema,
        cte_alias_policy="propagate",
        rewrite_ddl_types=options.rewrite_types,
        rewrite_type_expressions=options.rewrite_types,
        rewrite_comments=options.rewrite_comments,
        auto_apply_medium_confidence=options.auto_apply_medium_confidence,
        preserve_quote_style=True,
    )
    sql_res = rewrite_sql_deterministic(vsql, registry, sql_opts)
    stmt_tables: List[str] = list(sql_res.get("touched_tables") or [])
    for t in stmt_tables:
        touched_tables_out.add(t)

    sql_patches: List[RewritePatch] = list(sql_res.get("patches") or [])
    sql_advisories: List[RewriteAdvisory] = list(sql_res.get("advisories") or [])

    # Track projected Phase-1 XML patches within this embedded SQL block for exact Phase-2 projection
    block_p1_xml_patches: List[RewritePatch] = []
    p1_sql_patches = [p for p in sql_patches if p.phase == 1]

    for sp in p1_sql_patches:
        proj = builder.project_span(sp.start, sp.end)
        if proj is None:
            # Span crossed synthetic MyBatis dynamic tag -> escalate to Stage 2 AI advisory
            raw_pos = builder.first_raw_pos_near(sp.start)
            ln, cl = _offset_to_line_col(offsets, raw_pos)
            next_adv_seq[0] += 1
            advisories_out.append(
                RewriteAdvisory(
                    advisory_id=f"xadv_{next_adv_seq[0]}",
                    line=ln,
                    col=cl,
                    start=raw_pos,
                    end=min(len(xml_text), raw_pos + 1),
                    severity="WARN",
                    category="XML_EMBEDDED_SQL_REVIEW",
                    schema_name=sp.schema_name,
                    table_name=sp.table_name,
                    column_name=sp.original_col or sp.current_col,
                    risk_level=sp.risk_level,
                    message=f"内嵌 SQL 改动（`{sp.original_text}` → `{sp.replacement_text}`）跨越动态 XML 标签边界，建议 AI 手术刀或人工复核",
                    line_context=_get_line_text(lines, ln),
                    needs_llm=True,
                )
            )
            continue

        raw_s, raw_e, kind, quote = proj
        orig_xml_snip = xml_text[raw_s:raw_e]
        repl_xml_snip = _format_sql_replacement_for_xml(sp.replacement_text, kind, quote)
        if orig_xml_snip == repl_xml_snip:
            continue
        ln, cl = _offset_to_line_col(offsets, raw_s)
        end_ln, _ = _offset_to_line_col(offsets, max(raw_s, raw_e - 1))
        next_patch_seq[0] += 1
        mapped_kind = (
            f"{patch_prefix}_SQL_RENAME"
            if sp.kind.startswith("RENAME")
            else f"{patch_prefix}_SQL_TYPE_REWRITE"
        )
        xp_obj = RewritePatch(
            patch_id=f"xp_{next_patch_seq[0]}",
            start=raw_s,
            end=raw_e,
            line=ln,
            col=cl,
            end_line=end_ln,
            original_text=orig_xml_snip,
            replacement_text=repl_xml_snip,
            kind=mapped_kind,
            confidence=sp.confidence,
            source="DETERMINISTIC",
            selected=sp.selected,
            schema_name=sp.schema_name,
            table_name=sp.table_name,
            original_col=sp.original_col,
            current_col=sp.current_col,
            risk_level=sp.risk_level,
            reason=f"[XML 内嵌 SQL] {sp.reason}",
            line_context=_get_line_text(lines, ln),
            phase=1,
        )
        patches_out.append(xp_obj)
        block_p1_xml_patches.append(xp_obj)

    # Project Phase-2 SQL patches (e.g., ANSI CAST wrapping on renamed columns) using exact pre-P1 spans
    p2_sql_patches = [p for p in sql_patches if p.phase == 2]
    if p2_sql_patches:
        for sp in p2_sql_patches:
            has_placeholder = (
                "__mb_param_" in sp.original_text
                or "__mb_dyn_" in sp.original_text
                or "__mb_inc_" in sp.original_text
            )
            proj = None if has_placeholder else builder.project_span(sp.start, sp.end)
            if proj is None:
                raw_pos = builder.first_raw_pos_near(sp.start)
                ln, cl = _offset_to_line_col(offsets, raw_pos)
                next_adv_seq[0] += 1
                advisories_out.append(
                    RewriteAdvisory(
                        advisory_id=f"xadv_{next_adv_seq[0]}",
                        line=ln,
                        col=cl,
                        start=raw_pos,
                        end=min(len(xml_text), raw_pos + 1),
                        severity="WARN",
                        category="XML_EMBEDDED_SQL_REVIEW",
                        schema_name=sp.schema_name,
                        table_name=sp.table_name,
                        column_name=sp.current_col or sp.original_col,
                        risk_level=sp.risk_level,
                        message=(
                            f"内嵌 SQL 类型表达式建议（{sp.reason}）跨越 CDATA/XML 标签或动态参数边界，"
                            "已交由 AI 手术刀或人工复核"
                        ),
                        line_context=_get_line_text(lines, ln),
                        needs_llm=True,
                    )
                )
                continue

            raw_s, raw_e, kind, quote = proj
            # Reconstruct verbatim post-Phase-1 XML text inside [raw_s, raw_e)
            orig_xml_p2 = xml_text[raw_s:raw_e]
            inner_p1 = sorted(
                (xp for xp in block_p1_xml_patches if raw_s <= xp.start and xp.end <= raw_e),
                key=lambda x: (x.start, x.end),
                reverse=True,
            )
            last_inner_s = len(orig_xml_p2) + 1
            for xp in inner_p1:
                rel_s = xp.start - raw_s
                rel_e = xp.end - raw_s
                if 0 <= rel_s <= rel_e <= len(orig_xml_p2) and rel_e <= last_inner_s:
                    orig_xml_p2 = orig_xml_p2[:rel_s] + xp.replacement_text + orig_xml_p2[rel_e:]
                    last_inner_s = rel_s

            repl_xml_p2 = _format_sql_replacement_for_xml(sp.replacement_text, kind, quote)
            if orig_xml_p2 == repl_xml_p2:
                continue
            ln, cl = _offset_to_line_col(offsets, raw_s)
            next_patch_seq[0] += 1
            patches_out.append(
                RewritePatch(
                    patch_id=f"xp_{next_patch_seq[0]}",
                    start=raw_s,
                    end=raw_e,
                    line=ln,
                    col=cl,
                    end_line=ln + orig_xml_p2.count("\n"),
                    original_text=orig_xml_p2,
                    replacement_text=repl_xml_p2,
                    kind=f"{patch_prefix}_SQL_TYPE_REWRITE",
                    confidence=sp.confidence,
                    source="DETERMINISTIC",
                    selected=sp.selected,
                    schema_name=sp.schema_name,
                    table_name=sp.table_name,
                    original_col=sp.original_col,
                    current_col=sp.current_col,
                    risk_level=sp.risk_level,
                    reason=f"[XML 内嵌 SQL] {sp.reason}",
                    line_context=_get_line_text(lines, ln),
                    phase=2,
                )
            )

    for sa in sql_advisories:
        raw_pos = builder.first_raw_pos_near(sa.start) if sa.start >= 0 else fallback_start
        ln, cl = _offset_to_line_col(offsets, raw_pos) if raw_pos >= 0 else (fallback_line, fallback_col)
        next_adv_seq[0] += 1
        advisories_out.append(
            RewriteAdvisory(
                advisory_id=f"xadv_{next_adv_seq[0]}",
                line=ln,
                col=cl,
                start=raw_pos,
                end=min(len(xml_text), raw_pos + 1),
                severity=sa.severity,
                category=sa.category,
                schema_name=sa.schema_name,
                table_name=sa.table_name,
                column_name=sa.column_name,
                before_spec=sa.before_spec,
                after_spec=sa.after_spec,
                risk_level=sa.risk_level,
                message=f"[XML 内嵌 SQL] {sa.message}",
                line_context=_get_line_text(lines, ln),
                needs_llm=sa.needs_llm,
            )
        )

    return stmt_tables


# =========================================================================
# Profile 1：Amarsoft JBO 实体映射 XML 深度确定性改写 + 健康体检
# =========================================================================


def _extract_jbo_class_table_ref(cls_elem: XmlElement) -> Tuple[str, Optional[XmlElement]]:
    """提取 JBO <class> 对应的物理表名：优先 <manager>/<managerProperties>/<property name='table'>, 兜底 class@name."""
    for child in cls_elem.children:
        if child.local_tag.lower() == "manager":
            for mchild in child.children:
                if mchild.local_tag.lower() == "managerproperties":
                    for prop in mchild.children:
                        if prop.local_tag.lower() == "property" and prop.attr_val("name").strip().lower() == "table":
                            val = prop.attr_val("value").strip()
                            if val:
                                return val, prop
                elif mchild.local_tag.lower() == "property" and mchild.attr_val("name").strip().lower() == "table":
                    val = mchild.attr_val("value").strip()
                    if val:
                        return val, mchild
    return cls_elem.attr_val("name").strip(), None


def _collect_jbo_query_properties(cls_elem: XmlElement) -> List[Tuple[str, XmlElement]]:
    """收集 JBO <class> 中可能包含内嵌 SQL 的属性/子标签（query/where/orderBy/from 等）."""
    found: List[Tuple[str, XmlElement]] = []
    sql_prop_names = {"query", "sql", "where", "orderby", "order_by", "from", "select", "groupby"}

    def _walk(node: XmlElement) -> None:
        for ch in node.children:
            lt = ch.local_tag.lower()
            if lt == "property":
                pname = ch.attr_val("name").strip().lower()
                if pname in sql_prop_names:
                    found.append((pname, ch))
            elif lt in ("query", "sql"):
                found.append((lt, ch))
            elif lt in ("manager", "managerproperties", "queries"):
                _walk(ch)

    _walk(cls_elem)
    return found


def _rewrite_jbo_xml(
    xml_text: str,
    scan: XmlScanResult,
    registry: ChangeRegistry,
    options: XmlRewriteOptions,
    metadata_index: Optional[MetadataIndex],
    patches: List[RewritePatch],
    advisories: List[RewriteAdvisory],
    touched_tables: Set[str],
    next_patch_seq: List[int],
    next_adv_seq: List[int],
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    offsets = scan.offsets
    lines = xml_text.splitlines()
    current_col_lookup = _build_current_col_lookup(registry)

    class_elems = [e for e in scan.all_elements if e.local_tag.lower() == "class"]
    class_blocks: List[Dict[str, Any]] = []
    health = {
        "class_count": len(class_elems),
        "attribute_count": 0,
        "stale_key_count": 0,
        "duplicate_class_count": 0,
        "duplicate_attr_count": 0,
        "format_anomaly_count": 0,
        "metadata_drift_count": 0,
    }

    # Track duplicate <class> definitions across the file (by class@name and resolved physical table)
    seen_classes: Dict[str, List[XmlElement]] = {}

    for cls_elem in class_elems:
        cls_name = cls_elem.attr_val("name").strip()
        raw_table_ref, _ = _extract_jbo_class_table_ref(cls_elem)
        cls_key = (cls_name or raw_table_ref).lower()
        if cls_key:
            seen_classes.setdefault(cls_key, []).append(cls_elem)

        # Gather all <attribute> elements under this <class>
        attr_elems: List[XmlElement] = []
        for ch in cls_elem.children:
            if ch.local_tag.lower() == "attributes":
                for a_el in ch.children:
                    if a_el.local_tag.lower() == "attribute":
                        attr_elems.append(a_el)
            elif ch.local_tag.lower() == "attribute":
                attr_elems.append(ch)

        health["attribute_count"] += len(attr_elems)

        raw_attr_names = [a.attr_val("name").strip() for a in attr_elems if a.attr_val("name").strip()]
        hint_cols: Set[str] = {
            nm.lower() for nm in raw_attr_names if not _EXPR_COL_CHARS_RE.search(nm)
        }
        class_majority = _detect_class_case_majority(raw_attr_names)

        # Resolve against changelog registry & metadata index
        spec, ambig_cands, explicit_sch, bare_tbl = _resolve_xml_table_spec(
            raw_table_ref,
            registry=registry,
            metadata_index=metadata_index,
            default_schema=options.default_schema,
            hint_cols=hint_cols,
        )
        meta_spec: Optional[TableMetadataSpec] = None
        if metadata_index is not None and bare_tbl:
            pref_sch = spec.schema_name if spec is not None else (explicit_sch or options.default_schema)
            meta_spec, _ = metadata_index.resolve_table(
                pref_sch if explicit_sch or spec is not None else "",
                bare_tbl,
                default_schema=options.default_schema,
                hint_cols=hint_cols,
            )
            if meta_spec is None and options.sync_with_metadata:
                conflict_info = metadata_index.get_multi_conn_conflict(
                    pref_sch if explicit_sch or spec is not None else "",
                    bare_tbl,
                    default_schema=options.default_schema,
                )
                if conflict_info is not None:
                    c_sch, c_cids = conflict_info
                    next_adv_seq[0] += 1
                    advisories.append(
                        RewriteAdvisory(
                            advisory_id=f"xadv_{next_adv_seq[0]}",
                            line=cls_elem.line,
                            col=cls_elem.col,
                            start=cls_elem.open_start,
                            end=cls_elem.open_end,
                            severity="WARN",
                            category="XML_META_MULTI_CONN_CONFLICT",
                            schema_name=c_sch,
                            table_name=bare_tbl,
                            risk_level="L2",
                            message=(
                                f"[库表元数据漂移比对] 表 `{c_sch}.{bare_tbl}` 在多个数据源缓存中列定义/主键存在差异"
                                f"（共 {len(c_cids)} 个连接），为防止跨环境误覆写已跳过自动同步；请在顶部筛选单一数据源后重试"
                            ),
                            line_context=_get_line_text(lines, cls_elem.line),
                            needs_llm=False,
                        )
                    )

        cls_start_ln, _ = _offset_to_line_col(offsets, cls_elem.start)
        cls_end_ln, _ = _offset_to_line_col(offsets, max(cls_elem.start, cls_elem.end - 1))

        if spec is not None:
            touched_tables.add(spec.fqn)
        elif meta_spec is not None and options.sync_with_metadata:
            touched_tables.add(meta_spec.fqn)

        if spec is None and len(ambig_cands) > 1:
            cand_names = ", ".join(c.fqn for c in ambig_cands[:5])
            next_adv_seq[0] += 1
            advisories.append(
                RewriteAdvisory(
                    advisory_id=f"xadv_{next_adv_seq[0]}",
                    line=cls_elem.line,
                    col=cls_elem.col,
                    start=cls_elem.open_start,
                    end=cls_elem.open_end,
                    severity="WARN",
                    category="XML_AMBIGUOUS_TABLE",
                    table_name=bare_tbl or cls_name,
                    risk_level="L1",
                    message=(
                        f"JBO 实体 `<class name=\"{cls_name}\">`（表 `{raw_table_ref}`）命中多个 Schema 变更台账 "
                        f"[{cand_names}] 且字段重合度无法唯一消歧，请指定默认 Schema 或启用 AI 手术刀辅助判断"
                    ),
                    line_context=_get_line_text(lines, cls_elem.line),
                    needs_llm=True,
                )
            )

        spec_curr_map: Dict[str, ColumnChangeMapping] = (
            current_col_lookup.get((spec.schema_name.lower(), spec.table_name.lower()), {})
            if spec is not None
            else {}
        )
        # Build underscore-stripped rename lookup for low-confidence fuzzy alert
        fuzzy_rename_index: Dict[str, List[ColumnChangeMapping]] = {}
        if spec is not None:
            for orig_k, mapping in spec.rename_map.items():
                stripped = orig_k.replace("_", "")
                if stripped and stripped != orig_k:
                    fuzzy_rename_index.setdefault(stripped, []).append(mapping)

        # Track per-class renames, duplicates, post-rewrite column names
        seen_attr_names: Dict[str, List[XmlElement]] = {}
        renamed_in_class: Dict[str, str] = {}  # old_lower -> formatted_new_name
        fuzzy_renamed_in_class: Set[str] = set()  # old_lower keys that came from fuzzy match
        renamed_summary_pairs: List[str] = []
        post_attr_names_lower: Dict[str, str] = {}  # post_col_lower -> formatted_display_name

        for a_el in attr_elems:
            name_attr = a_el.get_attr("name")
            if name_attr is None:
                continue
            raw_col = name_attr.value
            col_stripped = raw_col.strip()
            col_l = col_stripped.lower()
            if not col_stripped:
                continue

            # Track duplicates within the same <class>
            seen_attr_names.setdefault(col_l, []).append(a_el)

            # Structural format anomaly checks (length="", trailing space in length/scale, non-upper type, LONG length>20)
            type_attr = a_el.get_attr("type")
            len_attr = a_el.get_attr("length")
            scale_attr = a_el.get_attr("scale")
            label_attr = a_el.get_attr("label")
            anomalies: List[str] = []
            if type_attr is not None and type_attr.value and type_attr.value != type_attr.value.upper():
                anomalies.append(f'type="{type_attr.value}" 大小写非规范（建议大写）')
            if len_attr is not None:
                if len_attr.value == "":
                    anomalies.append('length="" 为空串')
                elif len_attr.value != len_attr.value.strip():
                    anomalies.append(f'length="{len_attr.value}" 含首尾多余空格')
                elif (
                    type_attr is not None
                    and type_attr.value.strip().upper() == "LONG"
                    and len_attr.value.strip().isdigit()
                    and int(len_attr.value.strip()) > 20
                ):
                    anomalies.append(f'LONG 类型 length="{len_attr.value.strip()}" 异常偏大（常规应为 19）')
            if scale_attr is not None and scale_attr.value and scale_attr.value != scale_attr.value.strip():
                anomalies.append(f'scale="{scale_attr.value}" 含首尾多余空格')
            if anomalies:
                health["format_anomaly_count"] += 1
                next_adv_seq[0] += 1
                advisories.append(
                    RewriteAdvisory(
                        advisory_id=f"xadv_{next_adv_seq[0]}",
                        line=a_el.line,
                        col=a_el.col,
                        start=a_el.open_start,
                        end=a_el.open_end,
                        severity="INFO",
                        category="XML_ATTR_FORMAT_ANOMALY",
                        schema_name=spec.schema_name if spec else (meta_spec.schema_name if meta_spec else ""),
                        table_name=bare_tbl or cls_name,
                        column_name=col_stripped,
                        risk_level="L4",
                        message=f"`<class name=\"{cls_name}\">` 列 `{col_stripped}` 存在属性格式瑕疵：{'；'.join(anomalies)}",
                        line_context=_get_line_text(lines, a_el.line),
                        needs_llm=False,
                    )
                )

            # Expression-shaped attribute name (e.g., count(WRN_SGNL_NO))
            if _EXPR_COL_CHARS_RE.search(col_stripped):
                post_attr_names_lower[col_l] = col_stripped
                inner_idents = {w.lower() for w in _IDENT_TOKEN_RE.findall(col_stripped)}
                hit_renamed = (
                    [w for w in inner_idents if w in spec.rename_map]
                    if spec is not None
                    else []
                )
                next_adv_seq[0] += 1
                advisories.append(
                    RewriteAdvisory(
                        advisory_id=f"xadv_{next_adv_seq[0]}",
                        line=a_el.line,
                        col=a_el.col,
                        start=name_attr.value_start,
                        end=name_attr.value_end,
                        severity="WARN" if hit_renamed else "INFO",
                        category="XML_EXPR_ATTR_NAME",
                        schema_name=spec.schema_name if spec else "",
                        table_name=bare_tbl or cls_name,
                        column_name=col_stripped,
                        risk_level="L1" if hit_renamed else "L4",
                        message=(
                            f"检测到表达式形态列名 `name=\"{col_stripped}\"`，内部引用已改名列 {hit_renamed}，建议由 AI 手术刀精准改写"
                            if hit_renamed
                            else f"检测到表达式形态列名 `name=\"{col_stripped}\"`（非标准物理列名，已跳过自动改名）"
                        ),
                        line_context=_get_line_text(lines, a_el.line),
                        needs_llm=bool(hit_renamed),
                    )
                )
                continue

            # Column lookup order immune to a↔b swap and multi-connection conflicts:
            # 1. Conflicting renames -> ERROR, do NOT auto-rename
            if spec is not None and col_l in spec.conflicting_renames:
                post_attr_names_lower[col_l] = col_stripped
                conflicts = spec.conflicting_renames[col_l]
                targets = ", ".join(sorted({m.current_col_name for m in conflicts}))
                next_adv_seq[0] += 1
                advisories.append(
                    RewriteAdvisory(
                        advisory_id=f"xadv_{next_adv_seq[0]}",
                        line=name_attr.line,
                        col=name_attr.col,
                        start=name_attr.value_start,
                        end=name_attr.value_end,
                        severity="ERROR",
                        category="XML_CONFLICTING_RENAME",
                        schema_name=spec.schema_name,
                        table_name=spec.table_name,
                        column_name=col_stripped,
                        risk_level="L1",
                        message=f"列 `{col_stripped}` 在多数据源变更台账中存在冲突目标 [{targets}]，已阻断自动改名，请筛选单一数据源后重试",
                        line_context=_get_line_text(lines, name_attr.line),
                        needs_llm=False,
                    )
                )
                continue

            # 2. Exact rename_map match (including folded history chain A->B->C)
            matched_mapping: Optional[ColumnChangeMapping] = None
            is_rename_hit = False
            if spec is not None and col_l in spec.rename_map:
                matched_mapping = spec.rename_map[col_l]
                is_rename_hit = True
            elif spec is not None and col_l in spec_curr_map:
                # 3. Already current column name (idempotent check or type/comment-only change)
                matched_mapping = spec_curr_map[col_l]
                is_rename_hit = False

            if matched_mapping is not None:
                eff_new_name = col_stripped
                if is_rename_hit:
                    eff_new_name = format_jbo_col_name(
                        col_stripped,
                        matched_mapping.current_col_name,
                        class_majority=class_majority,
                    )
                    if eff_new_name != col_stripped:
                        next_patch_seq[0] += 1
                        patches.append(
                            RewritePatch(
                                patch_id=f"xp_{next_patch_seq[0]}",
                                start=name_attr.value_start,
                                end=name_attr.value_end,
                                line=name_attr.line,
                                col=name_attr.col,
                                end_line=name_attr.line,
                                original_text=name_attr.raw_value,
                                replacement_text=escape_xml_attr(eff_new_name, name_attr.quote),
                                kind="XML_ATTR_RENAME",
                                confidence="HIGH",
                                source="DETERMINISTIC",
                                selected=True,
                                schema_name=matched_mapping.schema_name,
                                table_name=matched_mapping.table_name,
                                original_col=matched_mapping.original_col_name,
                                current_col=matched_mapping.current_col_name,
                                risk_level=matched_mapping.risk_level,
                                reason=(
                                    f"JBO `<attribute name>` 字段改名：{spec.fqn}.{col_stripped} → {eff_new_name}"
                                    + (f"（标准 {matched_mapping.std_code}）" if matched_mapping.std_code else "")
                                ),
                                line_context=_get_line_text(lines, name_attr.line),
                                phase=1,
                            )
                        )
                        renamed_in_class[col_l] = eff_new_name
                        pair_txt = f"{col_stripped}→{eff_new_name}"
                        if pair_txt not in renamed_summary_pairs:
                            renamed_summary_pairs.append(pair_txt)

                post_attr_names_lower[eff_new_name.lower()] = eff_new_name

                # Atomic XML_TYPE_SPEC_SYNC (directly using matched_mapping, immune to swap!)
                eff_target_sql_type = matched_mapping.current_col_type
                if not eff_target_sql_type and options.sync_with_metadata and meta_spec is not None:
                    mc_fb = meta_spec.columns.get(eff_new_name.lower())
                    if mc_fb is not None:
                        eff_target_sql_type = mc_fb.data_type or mc_fb.normalized_type
                if options.rewrite_types and eff_target_sql_type:
                    tgt_t, tgt_len, tgt_sc, needs_llm_style, style_note = compute_conservative_jbo_type_spec(
                        eff_target_sql_type,
                        cur_type=type_attr.value if type_attr else "",
                        cur_length=len_attr.value if len_attr else None,
                        cur_scale=scale_attr.value if scale_attr else None,
                        db_type=matched_mapping.db_type or options.db_type,
                    )
                    if needs_llm_style:
                        next_adv_seq[0] += 1
                        advisories.append(
                            RewriteAdvisory(
                                advisory_id=f"xadv_{next_adv_seq[0]}",
                                line=a_el.line,
                                col=a_el.col,
                                start=a_el.open_start,
                                end=a_el.open_end,
                                severity="WARN",
                                category="XML_TYPE_STYLE_AMBIGUOUS",
                                schema_name=matched_mapping.schema_name,
                                table_name=matched_mapping.table_name,
                                column_name=eff_new_name,
                                before_spec=matched_mapping.original_col_type,
                                after_spec=eff_target_sql_type,
                                risk_level="L2",
                                message=style_note,
                                line_context=_get_line_text(lines, a_el.line),
                                needs_llm=True,
                            )
                        )
                    elif tgt_t is not None:
                        t_patches = _build_atomic_jbo_type_patches(
                            xml_text,
                            a_el,
                            tgt_type=tgt_t,
                            tgt_length=tgt_len,
                            tgt_scale=tgt_sc,
                        )
                        for sp_s, sp_e, orig_t_snip, new_t_snip in t_patches:
                            t_ln, t_cl = _offset_to_line_col(offsets, sp_s)
                            t_end_ln, _ = _offset_to_line_col(offsets, max(sp_s, sp_e - 1))
                            next_patch_seq[0] += 1
                            patches.append(
                                RewritePatch(
                                    patch_id=f"xp_{next_patch_seq[0]}",
                                    start=sp_s,
                                    end=sp_e,
                                    line=t_ln,
                                    col=t_cl,
                                    end_line=t_end_ln,
                                    original_text=orig_t_snip,
                                    replacement_text=new_t_snip,
                                    kind="XML_TYPE_SPEC_SYNC",
                                    confidence="HIGH",
                                    source="DETERMINISTIC",
                                    selected=True,
                                    schema_name=matched_mapping.schema_name,
                                    table_name=matched_mapping.table_name,
                                    original_col=matched_mapping.original_col_name,
                                    current_col=matched_mapping.current_col_name,
                                    risk_level="L2"
                                    if matched_mapping.before_family != matched_mapping.after_family
                                    else "L3",
                                    reason=(
                                        f"原子同步 JBO 类型规格（目标 SQL 类型 `{eff_target_sql_type}`）："
                                        f"{orig_t_snip} → {new_t_snip}"
                                    ),
                                    line_context=_get_line_text(lines, t_ln),
                                    phase=1,
                                )
                            )

                # Optional XML_LABEL_SYNC (corresponds to rewrite_comments)
                if (
                    options.rewrite_comments
                    and label_attr is not None
                    and matched_mapping.current_col_comment
                    and label_attr.value.strip() != matched_mapping.current_col_comment.strip()
                ):
                    new_lbl_raw = escape_xml_attr(matched_mapping.current_col_comment.strip(), label_attr.quote)
                    if new_lbl_raw != label_attr.raw_value:
                        next_patch_seq[0] += 1
                        patches.append(
                            RewritePatch(
                                patch_id=f"xp_{next_patch_seq[0]}",
                                start=label_attr.value_start,
                                end=label_attr.value_end,
                                line=label_attr.line,
                                col=label_attr.col,
                                end_line=label_attr.line,
                                original_text=label_attr.raw_value,
                                replacement_text=new_lbl_raw,
                                kind="XML_LABEL_SYNC",
                                confidence="HIGH",
                                source="DETERMINISTIC",
                                selected=True,
                                schema_name=matched_mapping.schema_name,
                                table_name=matched_mapping.table_name,
                                original_col=matched_mapping.original_col_name,
                                current_col=matched_mapping.current_col_name,
                                risk_level="L4",
                                reason=f"同步 JBO 中文 label：`{label_attr.value}` → `{matched_mapping.current_col_comment.strip()}`",
                                line_context=_get_line_text(lines, label_attr.line),
                                phase=1,
                            )
                        )
                continue

            # 4. Underscore-stripped low-confidence fuzzy match (ONLY alert / optional MEDIUM patch; NEVER strip underscores from new name!)
            stripped_col = col_l.replace("_", "")
            if (
                spec is not None
                and col_l not in spec.live_current_cols
                and stripped_col in fuzzy_rename_index
                and len(fuzzy_rename_index[stripped_col]) == 1
            ):
                fm = fuzzy_rename_index[stripped_col][0]
                eff_new_name = format_jbo_col_name(col_stripped, fm.current_col_name, class_majority=class_majority)
                if options.auto_apply_medium_confidence and eff_new_name != col_stripped:
                    post_attr_names_lower[eff_new_name.lower()] = eff_new_name
                    renamed_in_class[col_l] = eff_new_name
                    fuzzy_renamed_in_class.add(col_l)
                else:
                    post_attr_names_lower[col_l] = col_stripped
                next_adv_seq[0] += 1
                advisories.append(
                    RewriteAdvisory(
                        advisory_id=f"xadv_{next_adv_seq[0]}",
                        line=name_attr.line,
                        col=name_attr.col,
                        start=name_attr.value_start,
                        end=name_attr.value_end,
                        severity="WARN",
                        category="XML_FUZZY_COL_MATCH",
                        schema_name=spec.schema_name,
                        table_name=spec.table_name,
                        column_name=col_stripped,
                        before_spec=fm.original_col_name,
                        after_spec=eff_new_name,
                        risk_level="L1",
                        message=(
                            f"列 `{col_stripped}` 去下划线后与变更台账旧列 `{fm.original_col_name}` 疑似对应"
                            f"（建议改为标准名 `{eff_new_name}`，未剥离下划线），请复核确认或交由 AI 手术刀判定"
                        ),
                        line_context=_get_line_text(lines, name_attr.line),
                        needs_llm=True,
                    )
                )
                if eff_new_name != col_stripped:
                    next_patch_seq[0] += 1
                    patches.append(
                        RewritePatch(
                            patch_id=f"xp_{next_patch_seq[0]}",
                            start=name_attr.value_start,
                            end=name_attr.value_end,
                            line=name_attr.line,
                            col=name_attr.col,
                            end_line=name_attr.line,
                            original_text=name_attr.raw_value,
                            replacement_text=escape_xml_attr(eff_new_name, name_attr.quote),
                            kind="XML_ATTR_RENAME",
                            confidence="MEDIUM",
                            source="DETERMINISTIC",
                            selected=options.auto_apply_medium_confidence,
                            schema_name=fm.schema_name,
                            table_name=fm.table_name,
                            original_col=fm.original_col_name,
                            current_col=fm.current_col_name,
                            risk_level="L1",
                            reason=f"[去下划线模糊候选] `{col_stripped}` 疑似对应台账 `{fm.original_col_name}` → `{eff_new_name}`",
                            line_context=_get_line_text(lines, name_attr.line),
                            phase=1,
                        )
                    )
                continue

            # 5. Optional Workspace Metadata Drift Sync (for offline DBA migrations not in changelog!)
            post_attr_names_lower[col_l] = col_stripped
            if options.sync_with_metadata and meta_spec is not None:
                mcol = meta_spec.columns.get(col_l)
                if mcol is not None:
                    db_sql_type = mcol.data_type or mcol.normalized_type
                    if options.rewrite_types and db_sql_type:
                        tgt_t, tgt_len, tgt_sc, needs_llm_style, style_note = compute_conservative_jbo_type_spec(
                            db_sql_type,
                            cur_type=type_attr.value if type_attr else "",
                            cur_length=len_attr.value if len_attr else None,
                            cur_scale=scale_attr.value if scale_attr else None,
                            db_type=options.db_type,
                        )
                        if needs_llm_style:
                            health["metadata_drift_count"] += 1
                            next_adv_seq[0] += 1
                            advisories.append(
                                RewriteAdvisory(
                                    advisory_id=f"xadv_{next_adv_seq[0]}",
                                    line=a_el.line,
                                    col=a_el.col,
                                    start=a_el.open_start,
                                    end=a_el.open_end,
                                    severity="WARN",
                                    category="XML_META_TYPE_DRIFT",
                                    schema_name=meta_spec.schema_name,
                                    table_name=meta_spec.table_name,
                                    column_name=col_stripped,
                                    after_spec=db_sql_type,
                                    risk_level="L2",
                                    message=f"[元数据漂移比对] {style_note}",
                                    line_context=_get_line_text(lines, a_el.line),
                                    needs_llm=True,
                                )
                            )
                        elif tgt_t is not None:
                            t_patches = _build_atomic_jbo_type_patches(
                                xml_text,
                                a_el,
                                tgt_type=tgt_t,
                                tgt_length=tgt_len,
                                tgt_scale=tgt_sc,
                            )
                            if t_patches:
                                health["metadata_drift_count"] += 1
                                cur_fam = _normalize_jbo_type_name(type_attr.value if type_attr else "")
                                for sp_s, sp_e, orig_t_snip, new_t_snip in t_patches:
                                    t_ln, t_cl = _offset_to_line_col(offsets, sp_s)
                                    t_end_ln, _ = _offset_to_line_col(offsets, max(sp_s, sp_e - 1))
                                    next_patch_seq[0] += 1
                                    patches.append(
                                        RewritePatch(
                                            patch_id=f"xp_{next_patch_seq[0]}",
                                            start=sp_s,
                                            end=sp_e,
                                            line=t_ln,
                                            col=t_cl,
                                            end_line=t_end_ln,
                                            original_text=orig_t_snip,
                                            replacement_text=new_t_snip,
                                            kind="XML_META_TYPE_SYNC",
                                            confidence="HIGH",
                                            source="DETERMINISTIC",
                                            selected=True,
                                            schema_name=meta_spec.schema_name,
                                            table_name=meta_spec.table_name,
                                            original_col=col_stripped,
                                            current_col=mcol.column_name,
                                            risk_level="L2" if cur_fam != tgt_t else "L3",
                                            reason=(
                                                f"[库表元数据漂移同步] `{meta_spec.fqn}.{mcol.column_name}` 当前库表类型为 "
                                                f"`{db_sql_type}`：{orig_t_snip} → {new_t_snip}"
                                            ),
                                            line_context=_get_line_text(lines, t_ln),
                                            phase=1,
                                        )
                                    )
                    if (
                        options.rewrite_comments
                        and label_attr is not None
                        and mcol.column_comment
                        and label_attr.value.strip() != mcol.column_comment.strip()
                    ):
                        new_lbl_raw = escape_xml_attr(mcol.column_comment.strip(), label_attr.quote)
                        if new_lbl_raw != label_attr.raw_value:
                            health["metadata_drift_count"] += 1
                            next_patch_seq[0] += 1
                            patches.append(
                                RewritePatch(
                                    patch_id=f"xp_{next_patch_seq[0]}",
                                    start=label_attr.value_start,
                                    end=label_attr.value_end,
                                    line=label_attr.line,
                                    col=label_attr.col,
                                    end_line=label_attr.line,
                                    original_text=label_attr.raw_value,
                                    replacement_text=new_lbl_raw,
                                    kind="XML_META_LABEL_SYNC",
                                    confidence="HIGH",
                                    source="DETERMINISTIC",
                                    selected=True,
                                    schema_name=meta_spec.schema_name,
                                    table_name=meta_spec.table_name,
                                    original_col=col_stripped,
                                    current_col=mcol.column_name,
                                    risk_level="L4",
                                    reason=f"[库表元数据漂移同步] 注释对齐：`{label_attr.value}` → `{mcol.column_comment.strip()}`",
                                    line_context=_get_line_text(lines, label_attr.line),
                                    phase=1,
                                )
                            )
                else:
                    # Column in XML does NOT exist in live meta_columns -> possible offline DBA rename!
                    health["metadata_drift_count"] += 1
                    next_adv_seq[0] += 1
                    advisories.append(
                        RewriteAdvisory(
                            advisory_id=f"xadv_{next_adv_seq[0]}",
                            line=a_el.line,
                            col=a_el.col,
                            start=name_attr.value_start,
                            end=name_attr.value_end,
                            severity="WARN",
                            category="XML_META_COL_MISSING",
                            schema_name=meta_spec.schema_name,
                            table_name=meta_spec.table_name,
                            column_name=col_stripped,
                            risk_level="L1",
                            message=(
                                f"[库表元数据漂移] XML 列 `{col_stripped}` 在工作区表 `{meta_spec.fqn}` 缓存列中不存在，"
                                "可能已由 DBA 线下改名或删列，请核查或启用 AI 结合库表元数据辅助定位"
                            ),
                            line_context=_get_line_text(lines, a_el.line),
                            needs_llm=True,
                        )
                    )

        # Report duplicate <attribute> inside this <class> (NEVER auto-delete!)
        for col_l_dup, elems_dup in seen_attr_names.items():
            if len(elems_dup) > 1:
                health["duplicate_attr_count"] += 1
                dup_lines = ", ".join(f"L{e.line}" for e in elems_dup)
                next_adv_seq[0] += 1
                advisories.append(
                    RewriteAdvisory(
                        advisory_id=f"xadv_{next_adv_seq[0]}",
                        line=elems_dup[1].line,
                        col=elems_dup[1].col,
                        start=elems_dup[1].open_start,
                        end=elems_dup[1].open_end,
                        severity="WARN",
                        category="XML_DUPLICATE_ATTR",
                        schema_name=spec.schema_name if spec else (meta_spec.schema_name if meta_spec else ""),
                        table_name=bare_tbl or cls_name,
                        column_name=elems_dup[0].attr_val("name"),
                        risk_level="L3",
                        message=(
                            f"`<class name=\"{cls_name}\">` 内存在重复定义的 `<attribute name=\"{elems_dup[0].attr_val('name')}\">` "
                            f"（出现于 {dup_lines}）；已同步全部改写但未自动删除节点，请人工确认清理"
                        ),
                        line_context=_get_line_text(lines, elems_dup[1].line),
                        needs_llm=False,
                    )
                )

        # Sync keyAttributes & briefAttributes + stale orphan key audit + metadata PK sync
        for key_attr_name in ("keyAttributes", "briefAttributes"):
            k_attr = cls_elem.get_attr(key_attr_name)
            if k_attr is None:
                continue
            raw_keys_val = k_attr.value
            sep = ", " if ", " in raw_keys_val else ","
            raw_tokens = [tok.strip() for tok in raw_keys_val.split(",") if tok.strip()]

            new_tokens: List[str] = []
            key_changed = False
            key_used_fuzzy = False
            for tok in raw_tokens:
                tok_l = tok.lower()
                if tok_l in renamed_in_class:
                    mapped_tok = renamed_in_class[tok_l]
                    if mapped_tok != tok:
                        key_changed = True
                        if tok_l in fuzzy_renamed_in_class:
                            key_used_fuzzy = True
                    new_tokens.append(mapped_tok)
                elif spec is not None and tok_l in spec.rename_map:
                    # Even if <attribute> was already manually renamed earlier, fix stale keyAttributes!
                    fm = spec.rename_map[tok_l]
                    # Prefer exact casing of post-rewrite attribute if present
                    mapped_tok = post_attr_names_lower.get(
                        fm.current_col_name.lower(),
                        format_jbo_col_name(tok, fm.current_col_name, class_majority=class_majority),
                    )
                    if mapped_tok != tok:
                        key_changed = True
                    new_tokens.append(mapped_tok)
                else:
                    new_tokens.append(tok)

            if key_changed:
                new_val_str = sep.join(new_tokens)
                next_patch_seq[0] += 1
                patches.append(
                    RewritePatch(
                        patch_id=f"xp_{next_patch_seq[0]}",
                        start=k_attr.value_start,
                        end=k_attr.value_end,
                        line=k_attr.line,
                        col=k_attr.col,
                        end_line=k_attr.line,
                        original_text=k_attr.raw_value,
                        replacement_text=escape_xml_attr(new_val_str, k_attr.quote),
                        kind="XML_KEY_ATTR_SYNC",
                        confidence="MEDIUM" if key_used_fuzzy else "HIGH",
                        source="DETERMINISTIC",
                        selected=options.auto_apply_medium_confidence if key_used_fuzzy else True,
                        schema_name=spec.schema_name if spec else "",
                        table_name=bare_tbl or cls_name,
                        risk_level="L1",
                        reason=f"同步 `<class {key_attr_name}>` 主键/摘要列引用：`{raw_keys_val}` → `{new_val_str}`",
                        line_context=_get_line_text(lines, k_attr.line),
                        phase=1,
                    )
                )

            # Stale keyAttributes audit (case-insensitive against post-rewrite attributes!)
            if key_attr_name == "keyAttributes":
                effective_keys = new_tokens if key_changed else raw_tokens
                stale_keys = [k for k in effective_keys if k.lower() not in post_attr_names_lower]
                db_pks = list(meta_spec.primary_keys) if (meta_spec is not None and meta_spec.primary_keys) else []
                db_pks_in_attrs = [
                    post_attr_names_lower[pk.lower()]
                    for pk in db_pks
                    if pk.lower() in post_attr_names_lower
                ]
                all_db_pks_present = bool(db_pks) and len(db_pks_in_attrs) == len(db_pks)

                if stale_keys:
                    health["stale_key_count"] += 1
                    pk_hint = f"；工作区元数据主键为 `{','.join(db_pks)}`" if db_pks else ""
                    if options.sync_with_metadata and all_db_pks_present and not key_changed:
                        # Deterministic repair of stale keyAttributes from workspace meta_columns.is_primary_key!
                        repaired_val = sep.join(db_pks_in_attrs)
                        health["metadata_drift_count"] += 1
                        next_patch_seq[0] += 1
                        patches.append(
                            RewritePatch(
                                patch_id=f"xp_{next_patch_seq[0]}",
                                start=k_attr.value_start,
                                end=k_attr.value_end,
                                line=k_attr.line,
                                col=k_attr.col,
                                end_line=k_attr.line,
                                original_text=k_attr.raw_value,
                                replacement_text=escape_xml_attr(repaired_val, k_attr.quote),
                                kind="XML_META_PK_SYNC",
                                confidence="HIGH",
                                source="DETERMINISTIC",
                                selected=True,
                                schema_name=meta_spec.schema_name,
                                table_name=meta_spec.table_name,
                                risk_level="L1",
                                reason=(
                                    f"[库表元数据主键修复] 陈旧孤儿 `keyAttributes=\"{raw_keys_val}\"` 在当前列中不存在，"
                                    f"依据工作区主键缓存修正为 `{repaired_val}`"
                                ),
                                line_context=_get_line_text(lines, k_attr.line),
                                phase=1,
                            )
                        )
                        next_adv_seq[0] += 1
                        advisories.append(
                            RewriteAdvisory(
                                advisory_id=f"xadv_{next_adv_seq[0]}",
                                line=k_attr.line,
                                col=k_attr.col,
                                start=k_attr.value_start,
                                end=k_attr.value_end,
                                severity="WARN",
                                category="XML_STALE_KEY_ATTR",
                                schema_name=meta_spec.schema_name,
                                table_name=meta_spec.table_name,
                                column_name=",".join(stale_keys),
                                before_spec=raw_keys_val,
                                after_spec=repaired_val,
                                risk_level="L1",
                                message=(
                                    f"`<class name=\"{cls_name}\">` 的 `keyAttributes` 包含不存在的陈旧孤儿列 "
                                    f"{stale_keys}，已依据库表元数据主键生成修复补丁 `{repaired_val}`"
                                ),
                                line_context=_get_line_text(lines, k_attr.line),
                                needs_llm=False,
                            )
                        )
                    else:
                        next_adv_seq[0] += 1
                        advisories.append(
                            RewriteAdvisory(
                                advisory_id=f"xadv_{next_adv_seq[0]}",
                                line=k_attr.line,
                                col=k_attr.col,
                                start=k_attr.value_start,
                                end=k_attr.value_end,
                                severity="WARN",
                                category="XML_STALE_KEY_ATTR",
                                schema_name=spec.schema_name if spec else (meta_spec.schema_name if meta_spec else ""),
                                table_name=bare_tbl or cls_name,
                                column_name=",".join(stale_keys),
                                before_spec=raw_keys_val,
                                after_spec=",".join(db_pks_in_attrs) if all_db_pks_present else "",
                                risk_level="L1",
                                message=(
                                    f"`<class name=\"{cls_name}\">` 的 `keyAttributes` 引用了当前 `<attributes>` 中不存在的陈旧列 "
                                    f"{stale_keys}{pk_hint}，可启用「元数据漂移比对」或 AI 手术刀辅助修复"
                                ),
                                line_context=_get_line_text(lines, k_attr.line),
                                needs_llm=True,
                            )
                        )
                elif options.sync_with_metadata and all_db_pks_present and not key_changed:
                    # XML keyAttributes is valid (or empty), but differs from DB primary keys -> MEDIUM patch + WARN
                    eff_set = {k.lower() for k in effective_keys}
                    db_set = {pk.lower() for pk in db_pks}
                    if eff_set != db_set:
                        repaired_val = sep.join(db_pks_in_attrs)
                        health["metadata_drift_count"] += 1
                        next_adv_seq[0] += 1
                        advisories.append(
                            RewriteAdvisory(
                                advisory_id=f"xadv_{next_adv_seq[0]}",
                                line=k_attr.line,
                                col=k_attr.col,
                                start=k_attr.value_start,
                                end=k_attr.value_end,
                                severity="WARN",
                                category="XML_META_PK_DRIFT",
                                schema_name=meta_spec.schema_name,
                                table_name=meta_spec.table_name,
                                before_spec=raw_keys_val or "(空)",
                                after_spec=repaired_val,
                                risk_level="L2",
                                message=(
                                    f"[库表元数据主键漂移] `<class name=\"{cls_name}\">` 的 `keyAttributes=\"{raw_keys_val}\"` "
                                    f"与工作区库表主键 `{repaired_val}` 不一致（已生成中置信候选补丁，请按业务主键确认）"
                                ),
                                line_context=_get_line_text(lines, k_attr.line),
                                needs_llm=False,
                            )
                        )
                        next_patch_seq[0] += 1
                        patches.append(
                            RewritePatch(
                                patch_id=f"xp_{next_patch_seq[0]}",
                                start=k_attr.value_start,
                                end=k_attr.value_end,
                                line=k_attr.line,
                                col=k_attr.col,
                                end_line=k_attr.line,
                                original_text=k_attr.raw_value,
                                replacement_text=escape_xml_attr(repaired_val, k_attr.quote),
                                kind="XML_META_PK_SYNC",
                                confidence="MEDIUM",
                                source="DETERMINISTIC",
                                selected=options.auto_apply_medium_confidence,
                                schema_name=meta_spec.schema_name,
                                table_name=meta_spec.table_name,
                                risk_level="L2",
                                reason=f"[库表元数据主键对齐] `{raw_keys_val or '(空)'}` → `{repaired_val}`",
                                line_context=_get_line_text(lines, k_attr.line),
                                phase=1,
                            )
                        )

        # Bridge embedded SQL inside JBO <property name="query|where|orderBy|groupby|from|select"/> or <query>...</query>
        jbo_table_fqn = spec.fqn if spec is not None else (
            f"{options.default_schema}.{bare_tbl}" if options.default_schema and bare_tbl else bare_tbl
        )
        for prop_kind, prop_el in _collect_jbo_query_properties(cls_elem):
            val_attr = prop_el.get_attr("value")
            builder = _VirtualSqlBuilder()
            has_attr_sql = val_attr is not None and bool(val_attr.raw_value.strip())
            if has_attr_sql:
                inner_decoded = val_attr.value.strip()
            elif prop_el.nodes:
                inner_decoded = "".join(
                    (nval.raw if nval.is_cdata else _unescape_xml_simple(nval.raw))
                    for nkind, nval in prop_el.nodes
                    if nkind == "text"
                ).strip()
            else:
                inner_decoded = ""

            if not inner_decoded:
                continue

            starts_with_dml = bool(re.match(r"(?i)^(?:SELECT|WITH|UPDATE|DELETE|INSERT)\b", inner_decoded))
            synth_prefix = ""
            synth_suffix = ""
            if not starts_with_dml:
                if prop_kind == "where":
                    if re.match(r"(?i)^WHERE\b", inner_decoded):
                        synth_prefix = f"SELECT * FROM {jbo_table_fqn} O "
                    else:
                        synth_prefix = f"SELECT * FROM {jbo_table_fqn} O WHERE "
                elif prop_kind in ("orderby", "order_by"):
                    if re.match(r"(?i)^ORDER\s+BY\b", inner_decoded):
                        synth_prefix = f"SELECT * FROM {jbo_table_fqn} O "
                    else:
                        synth_prefix = f"SELECT * FROM {jbo_table_fqn} O ORDER BY "
                elif prop_kind == "groupby":
                    if re.match(r"(?i)^GROUP\s+BY\b", inner_decoded):
                        synth_prefix = f"SELECT * FROM {jbo_table_fqn} O "
                    else:
                        synth_prefix = f"SELECT * FROM {jbo_table_fqn} O GROUP BY "
                elif prop_kind == "select":
                    synth_prefix = "SELECT "
                    synth_suffix = f" FROM {jbo_table_fqn} O"
                elif prop_kind == "from":
                    if re.match(r"(?i)^FROM\b", inner_decoded):
                        synth_prefix = "SELECT * "
                    else:
                        synth_prefix = "SELECT * FROM "

            use_jbo_alias = jbo_table_fqn if (not synth_prefix or prop_kind == "from") else ""
            use_leading_from = bool(
                prop_kind == "from" and synth_prefix.upper().endswith("FROM ") and use_jbo_alias
            )
            if synth_prefix:
                builder.append_synth(synth_prefix)
            if has_attr_sql and val_attr is not None:
                builder.append_xml_raw(
                    val_attr.raw_value,
                    val_attr.value_start,
                    kind="XML_ATTR",
                    quote=val_attr.quote,
                    replace_mybatis_params=False,
                    jbo_alias_table_fqn=use_jbo_alias,
                    jbo_leading_from_alias=use_leading_from,
                )
            else:
                lead_pending = use_leading_from
                for nkind, nval in prop_el.nodes:
                    if nkind == "text":
                        seg: XmlTextSegment = nval
                        builder.append_xml_raw(
                            seg.raw,
                            seg.start,
                            kind="XML_CDATA" if seg.is_cdata else "XML_TEXT",
                            jbo_alias_table_fqn=use_jbo_alias,
                            jbo_leading_from_alias=lead_pending,
                        )
                        if seg.raw.strip():
                            lead_pending = False
            if synth_suffix:
                builder.append_synth(synth_suffix)
            if builder.build().strip():
                _bridge_embedded_sql(
                    xml_text=xml_text,
                    offsets=offsets,
                    lines=lines,
                    builder=builder,
                    registry=registry,
                    options=options,
                    patch_prefix="XML_JBO",
                    next_patch_seq=next_patch_seq,
                    next_adv_seq=next_adv_seq,
                    patches_out=patches,
                    advisories_out=advisories,
                    touched_tables_out=touched_tables,
                    fallback_line=prop_el.line,
                    fallback_col=prop_el.col,
                    fallback_start=prop_el.open_start,
                    fallback_end=prop_el.end,
                )

        # Per-<class> Java / AWE_DO_LIBRARY reference reminder when columns were renamed
        if renamed_summary_pairs:
            next_adv_seq[0] += 1
            advisories.append(
                RewriteAdvisory(
                    advisory_id=f"xadv_{next_adv_seq[0]}",
                    line=cls_elem.line,
                    col=cls_elem.col,
                    start=cls_elem.open_start,
                    end=cls_elem.open_end,
                    severity="INFO",
                    category="XML_JAVA_REF_NOTICE",
                    schema_name=spec.schema_name if spec else "",
                    table_name=bare_tbl or cls_name,
                    risk_level="L1",
                    message=(
                        f"`<class name=\"{cls_name}\">` 共改名 {len(renamed_summary_pairs)} 列"
                        f"（{', '.join(renamed_summary_pairs[:8])}"
                        f"{' 等' if len(renamed_summary_pairs) > 8 else ''}），"
                        "请同步排查 Java `getAttribute(...)` 及 `AWE_DO_LIBRARY` 显示模板引用"
                    ),
                    line_context=_get_line_text(lines, cls_elem.line),
                    needs_llm=False,
                )
            )

        class_blocks.append(
            {
                "class_name": cls_name,
                "table_ref": raw_table_ref,
                "resolved_fqn": spec.fqn if spec else (meta_spec.fqn if meta_spec else ""),
                "start_line": cls_start_ln,
                "end_line": cls_end_ln,
                "start_offset": cls_elem.start,
                "end_offset": cls_elem.end,
                "attr_names": list(post_attr_names_lower.values()),
                "meta_columns": list(meta_spec.columns.keys()) if meta_spec else [],
                "meta_primary_keys": list(meta_spec.primary_keys) if meta_spec else [],
            }
        )

    # Report duplicate <class> definitions across file (NEVER auto-delete!)
    for _ckey, dup_list in seen_classes.items():
        if len(dup_list) > 1:
            health["duplicate_class_count"] += 1
            dup_lines = ", ".join(f"L{e.line}" for e in dup_list)
            cname = dup_list[0].attr_val("name") or _ckey
            next_adv_seq[0] += 1
            advisories.append(
                RewriteAdvisory(
                    advisory_id=f"xadv_{next_adv_seq[0]}",
                    line=dup_list[1].line,
                    col=dup_list[1].col,
                    start=dup_list[1].open_start,
                    end=dup_list[1].open_end,
                    severity="WARN",
                    category="XML_DUPLICATE_CLASS",
                    table_name=cname,
                    risk_level="L2",
                    message=(
                        f"同文件存在重复定义的 `<class name=\"{cname}\">`（出现于 {dup_lines}）；"
                        "已对全部副本同步执行改写且未自动删除任何节点，请人工核对保留哪一份"
                    ),
                    line_context=_get_line_text(lines, dup_list[1].line),
                    needs_llm=False,
                )
            )

    return class_blocks, health


# =========================================================================
# Profile 2：MyBatis Mapper XML（<resultMap> + SQL 精确投影 + <include> 桥接）
# =========================================================================


def _build_mybatis_virtual_sql(
    elem: XmlElement,
    builder: _VirtualSqlBuilder,
    included_refids: List[str],
) -> None:
    """递归将 MyBatis SQL 标签树投影为可被 sql_rewriter 解析的虚拟 SQL."""
    for nkind, nval in elem.nodes:
        if nkind == "text":
            seg: XmlTextSegment = nval
            builder.append_xml_raw(
                seg.raw,
                seg.start,
                kind="XML_CDATA" if seg.is_cdata else "XML_TEXT",
                replace_mybatis_params=True,
            )
            continue

        child: XmlElement = nval
        lt = child.local_tag.lower()
        if lt == "where":
            # Emit WHERE 1=1 so leading AND/OR inside nested <if> remains syntactically valid SQL!
            builder.append_synth(" WHERE 1=1 ")
            _build_mybatis_virtual_sql(child, builder, included_refids)
            builder.append_synth(" ")
        elif lt == "set":
            builder.append_synth(" SET ")
            _build_mybatis_virtual_sql(child, builder, included_refids)
            builder.append_synth(" ")
        elif lt == "trim":
            pref = child.attr_val("prefix").strip()
            if pref:
                if pref.upper() == "WHERE":
                    builder.append_synth(" WHERE 1=1 ")
                else:
                    builder.append_synth(f" {pref} ")
            _build_mybatis_virtual_sql(child, builder, included_refids)
            suf = child.attr_val("suffix").strip()
            if suf:
                builder.append_synth(f" {suf} ")
        elif lt == "foreach":
            open_s = child.attr_val("open")
            close_s = child.attr_val("close")
            has_child_elems = any(nk == "elem" for nk, _ in child.nodes)
            raw_inner = "".join(
                (nv.raw if nv.is_cdata else _unescape_xml_simple(nv.raw))
                for nk, nv in child.nodes
                if nk == "text"
            )
            has_dollar_inner = "${" in raw_inner
            stripped_params = _MYBATIS_PARAM_RE.sub("", raw_inner)
            is_pure_param_list = (
                not has_child_elems
                and not has_dollar_inner
                and not re.sub(r"[\s,()]+", "", stripped_params)
            )
            if is_pure_param_list:
                if "(" in open_s or ")" in close_s:
                    builder.append_synth(" (NULL) ")
                else:
                    builder.append_synth(" NULL ")
            else:
                # Contains SQL clauses/column references (e.g. OR predicates, CASE WHEN, batch UPDATE) -> recurse!
                builder.append_synth(f" {open_s} " if open_s else " ")
                _build_mybatis_virtual_sql(child, builder, included_refids)
                builder.append_synth(f" {close_s} " if close_s else " ")
        elif lt == "include":
            refid = child.attr_val("refid").strip()
            if refid:
                included_refids.append(refid)
            builder.append_synth(" __mb_inc_0__ ")
        elif lt in ("if", "choose", "when", "otherwise"):
            builder.append_synth(" ")
            _build_mybatis_virtual_sql(child, builder, included_refids)
            builder.append_synth(" ")
        elif lt == "bind":
            builder.has_complex_dynamic = True
            builder.append_synth(" ")
        elif lt == "selectkey":
            # Separate sub-statement; skip inline expansion
            builder.append_synth(" ")
        else:
            builder.has_complex_dynamic = True
            builder.append_synth(" ")
            _build_mybatis_virtual_sql(child, builder, included_refids)
            builder.append_synth(" ")


def _rewrite_mybatis_xml(
    xml_text: str,
    scan: XmlScanResult,
    registry: ChangeRegistry,
    options: XmlRewriteOptions,
    metadata_index: Optional[MetadataIndex],
    patches: List[RewritePatch],
    advisories: List[RewriteAdvisory],
    touched_tables: Set[str],
    next_patch_seq: List[int],
    next_adv_seq: List[int],
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    offsets = scan.offsets
    lines = xml_text.splitlines()
    current_col_lookup = _build_current_col_lookup(registry)

    stmt_tags = {"select", "insert", "update", "delete"}
    sql_fragments: Dict[str, XmlElement] = {}
    result_maps: List[XmlElement] = []
    stmts: List[XmlElement] = []

    for el in scan.all_elements:
        lt = el.local_tag.lower()
        if lt == "sql" and el.attr_val("id").strip():
            sql_fragments[el.attr_val("id").strip()] = el
        elif lt == "resultmap":
            result_maps.append(el)
        elif lt in stmt_tags:
            stmts.append(el)

    class_blocks: List[Dict[str, Any]] = []
    health = {
        "class_count": len(result_maps) + len(stmts),
        "attribute_count": 0,
        "stale_key_count": 0,
        "duplicate_class_count": 0,
        "duplicate_attr_count": 0,
        "format_anomaly_count": 0,
        "metadata_drift_count": 0,
    }

    # Track host tables (+ aliases) for <include refid="..."> and <select resultMap="...">
    refid_host_tables: Dict[str, Set[str]] = {}
    refid_host_aliases: Dict[str, Dict[str, Set[str]]] = {}  # frag_id -> {fqn: {alias, ...}}
    resultmap_host_tables: Dict[str, Set[str]] = {}
    mapper_ns = ""
    for r in scan.roots:
        if r.local_tag.lower() in ("mapper", "sqlmap"):
            mapper_ns = r.attr_val("namespace").strip()
            break

    # Pass 1: Rewrite <select>/<insert>/<update>/<delete> embedded SQL
    for st_el in stmts:
        st_id = st_el.attr_val("id").strip()
        builder = _VirtualSqlBuilder()
        inc_refs: List[str] = []
        _build_mybatis_virtual_sql(st_el, builder, inc_refs)

        stmt_tables = _bridge_embedded_sql(
            xml_text=xml_text,
            offsets=offsets,
            lines=lines,
            builder=builder,
            registry=registry,
            options=options,
            patch_prefix="XML_MYBATIS",
            next_patch_seq=next_patch_seq,
            next_adv_seq=next_adv_seq,
            patches_out=patches,
            advisories_out=advisories,
            touched_tables_out=touched_tables,
            fallback_line=st_el.line,
            fallback_col=st_el.col,
            fallback_start=st_el.open_start,
            fallback_end=st_el.end,
        )

        # Also infer table names + aliases directly from raw SQL FROM/INTO/UPDATE/JOIN tokens for <include> / <resultMap>
        inferred_tables: Set[str] = set(stmt_tables)
        inferred_aliases: Dict[str, Set[str]] = {}
        vsql = builder.build()
        for m in re.finditer(
            r'(?i)\b(?:FROM|JOIN|INTO|UPDATE)\s+'
            r'((?:["`\[]?[A-Za-z_][\w$]*["`\]]?)(?:\.(?:["`\[]?[A-Za-z_][\w$]*["`\]]?))?)'
            r'(?:\s+(?:AS\s+)?(["`\[]?[A-Za-z_][\w$]*["`\]]?))?',
            vsql,
        ):
            raw_tref = m.group(1)
            if "." in raw_tref:
                p_sch, p_tbl = raw_tref.split(".", 1)
                c_sch = clean_identifier_input(p_sch)
                c_tbl = clean_identifier_input(p_tbl)
                tref = f"{c_sch}.{c_tbl}" if c_sch and c_tbl else (c_tbl or raw_tref)
            else:
                tref = clean_identifier_input(raw_tref) or raw_tref
            raw_alias = clean_identifier_input((m.group(2) or "").strip())
            eff_alias = raw_alias if (raw_alias and raw_alias.upper() not in _CLAUSE_STOP_ALIAS and not raw_alias.startswith("__mb_")) else ""
            resolved_fqn = ""
            sp, _, _, _ = _resolve_xml_table_spec(
                tref,
                registry=registry,
                metadata_index=metadata_index,
                default_schema=options.default_schema,
                hint_cols=set(),
            )
            if sp is not None:
                resolved_fqn = sp.fqn
            elif metadata_index is not None:
                sch_p, tbl_p = (tref.split(".", 1) if "." in tref else ("", tref))
                ms, _ = metadata_index.resolve_table(sch_p, tbl_p, default_schema=options.default_schema)
                if ms is not None:
                    resolved_fqn = ms.fqn
            if resolved_fqn:
                inferred_tables.add(resolved_fqn)
                if eff_alias:
                    inferred_aliases.setdefault(resolved_fqn, set()).add(eff_alias)

        for rid in inc_refs:
            target_rids = [rid]
            if mapper_ns and rid.startswith(mapper_ns + "."):
                target_rids.append(rid[len(mapper_ns) + 1 :])
            for trid in target_rids:
                refid_host_tables.setdefault(trid, set()).update(inferred_tables)
                for fqn_k, a_set in inferred_aliases.items():
                    refid_host_aliases.setdefault(trid, {}).setdefault(fqn_k, set()).update(a_set)
        rm_ref = st_el.attr_val("resultMap").strip()
        if rm_ref:
            resultmap_host_tables.setdefault(rm_ref, set()).update(inferred_tables)

        if builder.has_dynamic_dollar or builder.has_complex_dynamic:
            next_adv_seq[0] += 1
            advisories.append(
                RewriteAdvisory(
                    advisory_id=f"xadv_{next_adv_seq[0]}",
                    line=st_el.line,
                    col=st_el.col,
                    start=st_el.open_start,
                    end=st_el.end,
                    severity="WARN",
                    category="XML_MYBATIS_DYNAMIC_SQL",
                    table_name=",".join(sorted(inferred_tables)[:3]),
                    risk_level="L2",
                    message=(
                        f"MyBatis 语句 `<{st_el.local_tag} id=\"{st_id}\">` 包含 `${{...}}` 动态插值或复杂动态标签，"
                        "已对静态部分完成改写，动态片段建议启用 AI 手术刀复核"
                    ),
                    line_context=_get_line_text(lines, st_el.line),
                    needs_llm=True,
                )
            )

        s_ln, _ = _offset_to_line_col(offsets, st_el.start)
        e_ln, _ = _offset_to_line_col(offsets, max(st_el.start, st_el.end - 1))
        class_blocks.append(
            {
                "class_name": f"{st_el.local_tag}#{st_id}",
                "table_ref": ",".join(sorted(inferred_tables)),
                "resolved_fqn": next(iter(inferred_tables), ""),
                "start_line": s_ln,
                "end_line": e_ln,
                "start_offset": st_el.start,
                "end_offset": st_el.end,
                "attr_names": [],
                "meta_columns": [],
                "meta_primary_keys": [],
            }
        )

    # Pass 2: Rewrite <sql id="..."> fragments via host table (+ alias) scope association
    for frag_id, frag_el in sql_fragments.items():
        hosts = sorted(refid_host_tables.get(frag_id) or set())
        if len(hosts) == 1:
            host_fqn = hosts[0]
            alias_cands = sorted((refid_host_aliases.get(frag_id) or {}).get(host_fqn) or set())
            host_alias = alias_cands[0] if len(alias_cands) == 1 else ""
            from_expr = f"{host_fqn} {host_alias}" if host_alias else host_fqn

            # Probe rendered virtual SQL (including nested <where>/<set>/<if>/<trim> tags) to choose exact SQL wrapper
            probe_builder = _VirtualSqlBuilder()
            _build_mybatis_virtual_sql(frag_el, probe_builder, [])
            probe_sql = probe_builder.build().strip()
            if not host_alias and alias_cands:
                # Multiple aliases across callers: pick the alias explicitly referenced inside this fragment if unique
                used_aliases = [
                    al for al in alias_cands
                    if re.search(rf"(?i)\b{re.escape(al)}\s*\.", probe_sql)
                ]
                if len(used_aliases) == 1:
                    host_alias = used_aliases[0]
                    from_expr = f"{host_fqn} {host_alias}"

            builder = _VirtualSqlBuilder()
            if re.match(r"(?i)^(?:SELECT|WITH|INSERT|UPDATE|DELETE)\b", probe_sql):
                _build_mybatis_virtual_sql(frag_el, builder, [])
            elif re.match(r"(?i)^WHERE\b", probe_sql):
                builder.append_synth(f"SELECT * FROM {from_expr} ")
                _build_mybatis_virtual_sql(frag_el, builder, [])
            elif re.match(r"(?i)^(?:AND|OR)\b", probe_sql):
                builder.append_synth(f"SELECT * FROM {from_expr} WHERE 1=1 ")
                _build_mybatis_virtual_sql(frag_el, builder, [])
            elif re.match(r"(?i)^SET\b", probe_sql):
                builder.append_synth(f"UPDATE {from_expr} ")
                _build_mybatis_virtual_sql(frag_el, builder, [])
            elif re.match(r"(?i)^(?:ORDER\s+BY|GROUP\s+BY|HAVING)\b", probe_sql):
                builder.append_synth(f"SELECT * FROM {from_expr} ")
                _build_mybatis_virtual_sql(frag_el, builder, [])
            elif re.match(r"(?i)^(?:FROM|JOIN)\b", probe_sql):
                builder.append_synth("SELECT * ")
                _build_mybatis_virtual_sql(frag_el, builder, [])
            else:
                builder.append_synth("SELECT ")
                _build_mybatis_virtual_sql(frag_el, builder, [])
                builder.append_synth(f" FROM {from_expr}")

            _bridge_embedded_sql(
                xml_text=xml_text,
                offsets=offsets,
                lines=lines,
                builder=builder,
                registry=registry,
                options=options,
                patch_prefix="XML_MYBATIS",
                next_patch_seq=next_patch_seq,
                next_adv_seq=next_adv_seq,
                patches_out=patches,
                advisories_out=advisories,
                touched_tables_out=touched_tables,
                fallback_line=frag_el.line,
                fallback_col=frag_el.col,
                fallback_start=frag_el.open_start,
                fallback_end=frag_el.end,
            )
        elif len(hosts) > 1:
            next_adv_seq[0] += 1
            advisories.append(
                RewriteAdvisory(
                    advisory_id=f"xadv_{next_adv_seq[0]}",
                    line=frag_el.line,
                    col=frag_el.col,
                    start=frag_el.open_start,
                    end=frag_el.end,
                    severity="WARN",
                    category="XML_MYBATIS_DYNAMIC_SQL",
                    table_name=",".join(hosts[:4]),
                    risk_level="L1",
                    message=(
                        f"共享片段 `<sql id=\"{frag_id}\">` 被多张不同表语句引用 [{', '.join(hosts[:4])}]，"
                        "无法静态确定单一表归属，已交由 AI/人工复核"
                    ),
                    line_context=_get_line_text(lines, frag_el.line),
                    needs_llm=True,
                )
            )
        s_ln, _ = _offset_to_line_col(offsets, frag_el.start)
        e_ln, _ = _offset_to_line_col(offsets, max(frag_el.start, frag_el.end - 1))
        class_blocks.append(
            {
                "class_name": f"sql#{frag_id}",
                "table_ref": ",".join(hosts),
                "resolved_fqn": hosts[0] if len(hosts) == 1 else "",
                "start_line": s_ln,
                "end_line": e_ln,
                "start_offset": frag_el.start,
                "end_offset": frag_el.end,
                "attr_names": [],
                "meta_columns": [],
                "meta_primary_keys": [],
            }
        )

    # Pass 3: Rewrite <resultMap> column & jdbcType (including <constructor><idArg>/<arg>)
    for rm_el in result_maps:
        rm_id = rm_el.attr_val("id").strip()
        rm_type = rm_el.attr_val("type").strip()
        col_nodes: List[XmlElement] = []
        for ch in rm_el.children:
            clt = ch.local_tag.lower()
            if clt in ("id", "result", "arg", "idarg") and ch.get_attr("column") is not None:
                col_nodes.append(ch)
            elif clt == "constructor":
                for cch in ch.children:
                    if cch.local_tag.lower() in ("idarg", "arg") and cch.get_attr("column") is not None:
                        col_nodes.append(cch)
        health["attribute_count"] += len(col_nodes)
        hint_cols = {c.attr_val("column").strip().lower() for c in col_nodes if c.attr_val("column").strip()}
        col_majority = _detect_class_case_majority([c.attr_val("column").strip() for c in col_nodes])

        spec: Optional[TableChangeSpec] = None
        meta_spec: Optional[TableMetadataSpec] = None
        hosts = sorted(resultmap_host_tables.get(rm_id) or set())

        if len(hosts) == 1:
            spec, _, sch_h, tbl_h = _resolve_xml_table_spec(
                hosts[0],
                registry=registry,
                metadata_index=metadata_index,
                default_schema=options.default_schema,
                hint_cols=hint_cols,
            )
            if metadata_index is not None and tbl_h:
                meta_spec, _ = metadata_index.resolve_table(
                    sch_h, tbl_h, default_schema=options.default_schema, hint_cols=hint_cols
                )
        elif rm_type:
            simple_type = rm_type.rsplit(".", 1)[-1]
            for cand_name in (simple_type, _camel_to_snake(simple_type), f"t_{_camel_to_snake(simple_type)}"):
                sp, _, _, _ = _resolve_xml_table_spec(
                    cand_name,
                    registry=registry,
                    metadata_index=metadata_index,
                    default_schema=options.default_schema,
                    hint_cols=hint_cols,
                )
                if sp is not None:
                    spec = sp
                    break
            if spec is None and metadata_index is not None:
                for cand_name in (simple_type, _camel_to_snake(simple_type), f"t_{_camel_to_snake(simple_type)}"):
                    ms, _ = metadata_index.resolve_table(
                        "", cand_name, default_schema=options.default_schema, hint_cols=hint_cols
                    )
                    if ms is not None:
                        meta_spec = ms
                        break
        # Fallback: unique table overlap across registry if resultMap has >= 2 overlapping changed columns
        if spec is None and len(hint_cols) >= 1 and len(registry.by_schema_table) == 1:
            only_spec = next(iter(registry.by_schema_table.values()))
            if hint_cols & (set(only_spec.all_map.keys()) | set(only_spec.live_current_cols)):
                spec = only_spec

        if spec is not None:
            touched_tables.add(spec.fqn)
            if meta_spec is None and metadata_index is not None:
                meta_spec = metadata_index.by_schema_table.get(
                    (spec.schema_name.lower(), spec.table_name.lower())
                )

        spec_curr_map = (
            current_col_lookup.get((spec.schema_name.lower(), spec.table_name.lower()), {})
            if spec is not None
            else {}
        )

        for cn in col_nodes:
            col_attr = cn.get_attr("column")
            if col_attr is None:
                continue
            raw_col = col_attr.value.strip()
            col_l = raw_col.lower()
            if not raw_col:
                continue

            if spec is not None and col_l in spec.conflicting_renames:
                next_adv_seq[0] += 1
                advisories.append(
                    RewriteAdvisory(
                        advisory_id=f"xadv_{next_adv_seq[0]}",
                        line=col_attr.line,
                        col=col_attr.col,
                        start=col_attr.value_start,
                        end=col_attr.value_end,
                        severity="ERROR",
                        category="XML_CONFLICTING_RENAME",
                        schema_name=spec.schema_name,
                        table_name=spec.table_name,
                        column_name=raw_col,
                        risk_level="L1",
                        message=f"MyBatis `<resultMap id=\"{rm_id}\">` 列 `{raw_col}` 存在多数据源冲突改名，已拦截",
                        line_context=_get_line_text(lines, col_attr.line),
                        needs_llm=False,
                    )
                )
                continue

            mapping: Optional[ColumnChangeMapping] = None
            is_ren = False
            if spec is not None and col_l in spec.rename_map:
                mapping = spec.rename_map[col_l]
                is_ren = True
            elif spec is not None and col_l in spec_curr_map:
                mapping = spec_curr_map[col_l]

            target_sql_type = ""
            if mapping is not None:
                if is_ren:
                    new_col = format_jbo_col_name(raw_col, mapping.current_col_name, class_majority=col_majority)
                    if new_col != raw_col:
                        next_patch_seq[0] += 1
                        patches.append(
                            RewritePatch(
                                patch_id=f"xp_{next_patch_seq[0]}",
                                start=col_attr.value_start,
                                end=col_attr.value_end,
                                line=col_attr.line,
                                col=col_attr.col,
                                end_line=col_attr.line,
                                original_text=col_attr.raw_value,
                                replacement_text=escape_xml_attr(new_col, col_attr.quote),
                                kind="XML_MYBATIS_COLUMN_RENAME",
                                confidence="HIGH",
                                source="DETERMINISTIC",
                                selected=True,
                                schema_name=mapping.schema_name,
                                table_name=mapping.table_name,
                                original_col=mapping.original_col_name,
                                current_col=mapping.current_col_name,
                                risk_level=mapping.risk_level,
                                reason=f"MyBatis `<resultMap id=\"{rm_id}\">` 列映射改名：{raw_col} → {new_col}",
                                line_context=_get_line_text(lines, col_attr.line),
                                phase=1,
                            )
                        )
                target_sql_type = mapping.current_col_type
            elif options.sync_with_metadata and meta_spec is not None and col_l in meta_spec.columns:
                mcol = meta_spec.columns[col_l]
                target_sql_type = mcol.data_type or mcol.normalized_type

            jdbc_attr = cn.get_attr("jdbcType")
            if options.rewrite_types and jdbc_attr is not None and target_sql_type:
                tgt_jdbc = compute_mybatis_jdbc_type(target_sql_type, db_type=options.db_type)
                cur_jdbc = jdbc_attr.value.strip().upper()
                # Conservative: treat NUMERIC and DECIMAL as compatible unless family changed
                equiv = (
                    cur_jdbc == tgt_jdbc
                    or ({cur_jdbc, tgt_jdbc} <= {"NUMERIC", "DECIMAL"})
                    or ({cur_jdbc, tgt_jdbc} <= {"INT", "INTEGER"})
                )
                if tgt_jdbc and not equiv:
                    next_patch_seq[0] += 1
                    patches.append(
                        RewritePatch(
                            patch_id=f"xp_{next_patch_seq[0]}",
                            start=jdbc_attr.value_start,
                            end=jdbc_attr.value_end,
                            line=jdbc_attr.line,
                            col=jdbc_attr.col,
                            end_line=jdbc_attr.line,
                            original_text=jdbc_attr.raw_value,
                            replacement_text=escape_xml_attr(tgt_jdbc, jdbc_attr.quote),
                            kind="XML_MYBATIS_JDBCTYPE_SYNC",
                            confidence="HIGH",
                            source="DETERMINISTIC",
                            selected=True,
                            schema_name=spec.schema_name if spec else (meta_spec.schema_name if meta_spec else ""),
                            table_name=spec.table_name if spec else (meta_spec.table_name if meta_spec else ""),
                            original_col=raw_col,
                            current_col=mapping.current_col_name if mapping else raw_col,
                            risk_level="L2",
                            reason=f"同步 MyBatis `jdbcType`（目标 `{target_sql_type}`）：{cur_jdbc} → {tgt_jdbc}",
                            line_context=_get_line_text(lines, jdbc_attr.line),
                            phase=1,
                        )
                    )

        s_ln, _ = _offset_to_line_col(offsets, rm_el.start)
        e_ln, _ = _offset_to_line_col(offsets, max(rm_el.start, rm_el.end - 1))
        class_blocks.append(
            {
                "class_name": f"resultMap#{rm_id}",
                "table_ref": spec.fqn if spec else rm_type,
                "resolved_fqn": spec.fqn if spec else (meta_spec.fqn if meta_spec else ""),
                "start_line": s_ln,
                "end_line": e_ln,
                "start_offset": rm_el.start,
                "end_offset": rm_el.end,
                "attr_names": list(hint_cols),
                "meta_columns": list(meta_spec.columns.keys()) if meta_spec else [],
                "meta_primary_keys": list(meta_spec.primary_keys) if meta_spec else [],
            }
        )

    return class_blocks, health


# =========================================================================
# Profile 3：通用 XML 兜底（含 Hibernate 轻量映射 + 最小封闭子树定位交 Stage 2 AI）
# =========================================================================


def _rewrite_generic_xml(
    xml_text: str,
    scan: XmlScanResult,
    registry: ChangeRegistry,
    options: XmlRewriteOptions,
    metadata_index: Optional[MetadataIndex],
    patches: List[RewritePatch],
    advisories: List[RewriteAdvisory],
    touched_tables: Set[str],
    next_patch_seq: List[int],
    next_adv_seq: List[int],
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    offsets = scan.offsets
    lines = xml_text.splitlines()
    health = {
        "class_count": 0,
        "attribute_count": 0,
        "stale_key_count": 0,
        "duplicate_class_count": 0,
        "duplicate_attr_count": 0,
        "format_anomaly_count": 0,
        "metadata_drift_count": 0,
    }
    class_blocks: List[Dict[str, Any]] = []

    known_tables: Set[str] = set(registry.by_table_only.keys())
    if options.sync_with_metadata and metadata_index is not None:
        known_tables |= set(metadata_index.by_table_only.keys())

    known_old_cols: Dict[str, List[ColumnChangeMapping]] = {}
    for m in registry.mappings:
        if m.name_changed:
            known_old_cols.setdefault(m.original_col_name.lower(), []).append(m)
            for h in m.historical_names:
                hl = (h or "").strip().lower()
                if hl and hl != m.current_col_name.lower():
                    known_old_cols.setdefault(hl, []).append(m)

    # Light deterministic support for Hibernate .hbm.xml (<hibernate-mapping> + <class table="..."> + <id/property column="...">)
    is_hibernate = any(r.local_tag.lower() == "hibernate-mapping" for r in scan.roots)
    if is_hibernate:
        for cls_el in [e for e in scan.all_elements if e.local_tag.lower() == "class" and e.attr_val("table")]:
            health["class_count"] += 1
            tbl_ref = cls_el.attr_val("table").strip()
            sch_attr = cls_el.attr_val("schema").strip()
            full_ref = f"{sch_attr}.{tbl_ref}" if sch_attr and "." not in tbl_ref else tbl_ref
            prop_els = [
                c for c in cls_el.children
                if c.local_tag.lower() in ("id", "property", "key-property", "many-to-one")
                and c.get_attr("column") is not None
            ]
            health["attribute_count"] += len(prop_els)
            hint_cols = {c.attr_val("column").strip().lower() for c in prop_els if c.attr_val("column").strip()}
            spec, _, _, _ = _resolve_xml_table_spec(
                full_ref,
                registry=registry,
                metadata_index=metadata_index,
                default_schema=options.default_schema,
                hint_cols=hint_cols,
            )
            if spec is not None:
                touched_tables.add(spec.fqn)
                maj = _detect_class_case_majority([c.attr_val("column").strip() for c in prop_els])
                for pe in prop_els:
                    ca = pe.get_attr("column")
                    if ca is None:
                        continue
                    cl = ca.value.strip().lower()
                    if cl in spec.rename_map and cl not in spec.conflicting_renames:
                        fm = spec.rename_map[cl]
                        new_c = format_jbo_col_name(ca.value.strip(), fm.current_col_name, class_majority=maj)
                        if new_c != ca.value.strip():
                            next_patch_seq[0] += 1
                            patches.append(
                                RewritePatch(
                                    patch_id=f"xp_{next_patch_seq[0]}",
                                    start=ca.value_start,
                                    end=ca.value_end,
                                    line=ca.line,
                                    col=ca.col,
                                    end_line=ca.line,
                                    original_text=ca.raw_value,
                                    replacement_text=escape_xml_attr(new_c, ca.quote),
                                    kind="XML_GENERIC_COLUMN_RENAME",
                                    confidence="HIGH",
                                    source="DETERMINISTIC",
                                    selected=True,
                                    schema_name=fm.schema_name,
                                    table_name=fm.table_name,
                                    original_col=fm.original_col_name,
                                    current_col=fm.current_col_name,
                                    risk_level=fm.risk_level,
                                    reason=f"Hibernate 映射列改名：{spec.fqn}.{ca.value.strip()} → {new_c}",
                                    line_context=_get_line_text(lines, ca.line),
                                    phase=1,
                                )
                            )
            s_ln, _ = _offset_to_line_col(offsets, cls_el.start)
            e_ln, _ = _offset_to_line_col(offsets, max(cls_el.start, cls_el.end - 1))
            class_blocks.append(
                {
                    "class_name": cls_el.attr_val("name") or tbl_ref,
                    "table_ref": full_ref,
                    "resolved_fqn": spec.fqn if spec else "",
                    "start_line": s_ln,
                    "end_line": e_ln,
                    "start_offset": cls_el.start,
                    "end_offset": cls_el.end,
                    "attr_names": list(hint_cols),
                    "meta_columns": [],
                    "meta_primary_keys": [],
                }
            )
        return class_blocks, health

    # Generic XML scanner: skip comments/PI/DOCTYPE (already handled by scan_xml_structure)
    # Locate elements whose attributes or text mention known tables or renamed old columns
    hit_subtrees: Dict[int, Dict[str, Any]] = {}  # id(container_elem) -> info
    patched_offsets: Set[int] = {p.start for p in patches}

    def _find_enclosing_subtree(el: XmlElement) -> XmlElement:
        cur = el
        best = el
        while cur.parent is not None:
            p = cur.parent
            s_ln, _ = _offset_to_line_col(offsets, p.start)
            e_ln, _ = _offset_to_line_col(offsets, max(p.start, p.end - 1))
            if (e_ln - s_ln + 1) <= 80 and p.parent is not None:
                best = p
                if p.local_tag.lower() in (
                    "class", "entity", "table", "mapping", "model", "dataset",
                    "query", "report", "template", "item", "record", "node", "object",
                ):
                    return p
            cur = p
        return best

    for el in scan.all_elements:
        matched_tbls: Set[str] = set()
        matched_cols: Set[str] = set()

        for a in el.attrs:
            if a.value_start in patched_offsets:
                continue
            words = {w.lower() for w in _IDENT_TOKEN_RE.findall(a.value)}
            for w in words:
                if w in known_tables:
                    matched_tbls.add(w)
                if w in known_old_cols:
                    matched_cols.add(w)

        for nkind, nval in el.nodes:
            if nkind != "text":
                continue
            seg: XmlTextSegment = nval
            decoded = seg.raw if seg.is_cdata else _unescape_xml_simple(seg.raw)
            words = {w.lower() for w in _IDENT_TOKEN_RE.findall(decoded)}
            for w in words:
                if w in known_tables:
                    matched_tbls.add(w)
                if w in known_old_cols:
                    matched_cols.add(w)

        if matched_tbls or matched_cols:
            sub = _find_enclosing_subtree(el)
            info = hit_subtrees.setdefault(
                id(sub),
                {"elem": sub, "tables": set(), "cols": set()},
            )
            info["tables"].update(matched_tbls)
            info["cols"].update(matched_cols)

    for info in hit_subtrees.values():
        sub_el: XmlElement = info["elem"]
        hit_t = sorted(info["tables"])
        hit_c = sorted(info["cols"])
        if not hit_c and not hit_t:
            continue
        for t in hit_t:
            cands = registry.by_table_only.get(t) or []
            if len(cands) == 1:
                touched_tables.add(cands[0].fqn)
        s_ln, _ = _offset_to_line_col(offsets, sub_el.start)
        e_ln, _ = _offset_to_line_col(offsets, max(sub_el.start, sub_el.end - 1))
        health["class_count"] += 1
        class_blocks.append(
            {
                "class_name": f"{sub_el.tag}@L{s_ln}",
                "table_ref": ",".join(hit_t),
                "resolved_fqn": "",
                "start_line": s_ln,
                "end_line": e_ln,
                "start_offset": sub_el.start,
                "end_offset": sub_el.end,
                "attr_names": [],
                "meta_columns": [],
                "meta_primary_keys": [],
            }
        )
        next_adv_seq[0] += 1
        advisories.append(
            RewriteAdvisory(
                advisory_id=f"xadv_{next_adv_seq[0]}",
                line=sub_el.line,
                col=sub_el.col,
                start=sub_el.open_start,
                end=sub_el.end,
                severity="WARN",
                category="XML_GENERIC_REWRITE_CANDIDATE",
                table_name=",".join(hit_t[:3]),
                column_name=",".join(hit_c[:5]),
                risk_level="L1" if hit_c else "L3",
                message=(
                    f"通用 XML 子树 `<{sub_el.tag}>` (L{s_ln}-L{e_ln}) 命中变更台账表/旧列"
                    f"（表: {hit_t[:4] or '未显式'}, 旧列: {hit_c[:6] or '无'}），"
                    "请切换为「规则引擎 + AI 手术刀增强」由 AI 执行局部安全打补丁"
                ),
                line_context=_get_line_text(lines, sub_el.line),
                needs_llm=True,
            )
        )

    return class_blocks, health


# =========================================================================
# 顶层入口：rewrite_xml_deterministic
# =========================================================================


def rewrite_xml_deterministic(
    xml_text: str,
    registry: ChangeRegistry,
    options: Optional[XmlRewriteOptions] = None,
    *,
    metadata_index: Optional[MetadataIndex] = None,
) -> Dict[str, Any]:
    """执行 XML Stage 1 确定性精确 Span 改写与结构健康体检（0 Token）."""
    opts = options or XmlRewriteOptions()
    scan = scan_xml_structure(xml_text)
    offsets = scan.offsets
    lines = xml_text.splitlines()
    profile = detect_xml_profile(scan, opts.profile)

    patches: List[RewritePatch] = []
    advisories: List[RewriteAdvisory] = []
    touched_tables: Set[str] = set()
    next_patch_seq = [0]
    next_adv_seq = [0]

    # Encoding declaration check (e.g., encoding="GBK" while output is UTF-8)
    enc_decl = scan.encoding_decl
    if enc_decl and enc_decl.upper().replace("_", "-") not in ("UTF-8", "UTF8"):
        ea = scan.encoding_attr
        ln = ea.line if ea else 1
        cl = ea.col if ea else 1
        next_adv_seq[0] += 1
        advisories.append(
            RewriteAdvisory(
                advisory_id=f"xadv_{next_adv_seq[0]}",
                line=ln,
                col=cl,
                start=ea.attr_start if ea else 0,
                end=ea.attr_end if ea else 0,
                severity="WARN",
                category="XML_ENCODING_MISMATCH",
                risk_level="L2",
                message=(
                    f'原 XML 头部声明 `encoding="{enc_decl}"`，而 Data.O.G 导出为 UTF-8 编码，'
                    "Java 端直接加载可能导致中文 label 乱码；建议勾选修正声明为 UTF-8 或以原编码保存"
                ),
                line_context=_get_line_text(lines, ln),
                needs_llm=False,
            )
        )
        if ea is not None and opts.fix_encoding_declaration:
            next_patch_seq[0] += 1
            patches.append(
                RewritePatch(
                    patch_id=f"xp_{next_patch_seq[0]}",
                    start=ea.value_start,
                    end=ea.value_end,
                    line=ea.line,
                    col=ea.col,
                    end_line=ea.line,
                    original_text=ea.raw_value,
                    replacement_text="UTF-8",
                    kind="XML_ENCODING_FIX",
                    confidence="HIGH",
                    source="DETERMINISTIC",
                    selected=True,
                    risk_level="L2",
                    reason=f'修正 XML 声明编码：`encoding="{enc_decl}"` → `encoding="UTF-8"`',
                    line_context=_get_line_text(lines, ea.line),
                    phase=1,
                )
            )

    if profile == "jbo":
        class_blocks, health = _rewrite_jbo_xml(
            xml_text,
            scan,
            registry,
            opts,
            metadata_index,
            patches,
            advisories,
            touched_tables,
            next_patch_seq,
            next_adv_seq,
        )
    elif profile == "mybatis":
        class_blocks, health = _rewrite_mybatis_xml(
            xml_text,
            scan,
            registry,
            opts,
            metadata_index,
            patches,
            advisories,
            touched_tables,
            next_patch_seq,
            next_adv_seq,
        )
    else:
        class_blocks, health = _rewrite_generic_xml(
            xml_text,
            scan,
            registry,
            opts,
            metadata_index,
            patches,
            advisories,
            touched_tables,
            next_patch_seq,
            next_adv_seq,
        )

    # Deduplicate overlapping Phase-1 spans (strictly keep earliest non-overlapping)
    p1_sorted = sorted((p for p in patches if p.phase == 1), key=lambda p: (p.start, p.end))
    dedup_p1: List[RewritePatch] = []
    last_end = -1
    last_was_zero = False
    for p in p1_sorted:
        is_zero = p.start == p.end
        if p.start < last_end or (is_zero and last_was_zero and p.start == last_end):
            continue
        dedup_p1.append(p)
        last_end = p.end
        last_was_zero = is_zero
    p2_list = [p for p in patches if p.phase != 1]
    # Adjust deterministic Phase-2 (line, col) to exact post-Phase-1 coordinates on XML
    selected_p1 = [p for p in dedup_p1 if p.selected]
    p2_det = [p for p in p2_list if p.source == "DETERMINISTIC"]
    if p2_det and selected_p1:
        p1_xml = apply_patches(xml_text, selected_p1, {p.patch_id for p in selected_p1})
        p1_offsets = _build_line_offsets(p1_xml)
        for p in p2_det:
            delta = sum(
                len(q.replacement_text) - (q.end - q.start)
                for q in selected_p1
                if q.end <= p.start
            )
            adj_pos = max(0, min(len(p1_xml), p.start + delta))
            ln, cl = _offset_to_line_col(p1_offsets, adj_pos)
            p.line = ln
            p.col = cl
            p.end_line = ln + p.original_text.count("\n")

    all_patches = dedup_p1 + p2_list
    all_patches.sort(key=lambda p: (p.line, p.phase, p.start))
    advisories.sort(key=lambda a: (a.line, a.col))

    rewritten_xml = apply_patches(xml_text, all_patches)
    diff_text = build_unified_diff(xml_text, rewritten_xml)

    return {
        "profile": profile,
        "encoding_declared": enc_decl or "UTF-8",
        "rewritten_xml": rewritten_xml,
        "unified_diff": diff_text,
        "touched_tables": sorted(touched_tables),
        "patches": all_patches,
        "advisories": advisories,
        "class_blocks": class_blocks,
        "health_summary": health,
    }
