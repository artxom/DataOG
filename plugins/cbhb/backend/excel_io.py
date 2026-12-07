"""渤海银行 PG / DWS 双模板 Excel 精确导出与历史模板回导引擎 (excel_io.py)."""

from __future__ import annotations

import datetime
from decimal import Decimal
import io
import re
from typing import Any, Dict, List, Optional, Set, Tuple

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.hyperlink import Hyperlink

from .constants import (
    COL_WIDTHS_CATALOG,
    COL_WIDTHS_INDEX,
    DWS_HEADERS,
    PG_HEADERS,
    SHEET_NAMES,
    format_column_data_type,
    normalize_vocab_value,
)

_HEADER_FILL = PatternFill(fill_type="solid", start_color="D9E1F2", end_color="D9E1F2")
_HEADER_FONT = Font(name="Calibri", size=11, bold=True, color="1F2937")
_BODY_FONT = Font(name="宋体", size=11, bold=False, color="111827")
_LINK_FONT = Font(name="宋体", size=11, underline="single", color="0563C1")
_THIN_SIDE = Side(style="thin", color="D1D5DB")
_CELL_BORDER = Border(left=_THIN_SIDE, right=_THIN_SIDE, top=_THIN_SIDE, bottom=_THIN_SIDE)
_HEADER_ALIGN = Alignment(horizontal="center", vertical="center", wrap_text=True)
_BODY_ALIGN = Alignment(horizontal="left", vertical="center", wrap_text=False)
_CENTER_ALIGN = Alignment(horizontal="center", vertical="center", wrap_text=False)

# XML 1.0 / openpyxl 禁止写入工作表的控制字符、孤立 UTF-16 代理项及 BOM 非字符（保留合法的 \t、\n、\r）
_EXCEL_ILLEGAL_CHARS_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff\ufffe\uffff]"
)


def sanitize_excel_cell(val: Any) -> Any:
    """清洗写入 Excel 单元格的值：剔除 XML 1.0 非法控制字符，保留数值/日期标量与合法换行."""
    if val is None or isinstance(val, (bool, int, float, Decimal)):
        return val
    if isinstance(val, datetime.datetime):
        if val.tzinfo is not None:
            return _EXCEL_ILLEGAL_CHARS_RE.sub("", val.isoformat(sep=" "))
        return val
    if isinstance(val, (datetime.date, datetime.time, datetime.timedelta)):
        return val
    if isinstance(val, (bytes, bytearray, memoryview)):
        val = bytes(val).decode("utf-8", errors="replace")
    elif not isinstance(val, str):
        val = str(val)
    return _EXCEL_ILLEGAL_CHARS_RE.sub("", val)


def _norm_header(raw: Any) -> str:
    s = str(raw or "").strip()
    return re.sub(r"\s+", "", s).lower()


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, (bytes, bytearray, memoryview)):
        s = bytes(val).decode("utf-8", errors="replace")
    else:
        s = str(val)
    return _EXCEL_ILLEGAL_CHARS_RE.sub("", s).strip()


def _write_cell(
    ws: Any,
    row: int,
    column: int,
    value: Any,
    *,
    allow_formula: bool = False,
) -> Any:
    cleaned = sanitize_excel_cell(value)
    cell = ws.cell(row=row, column=column, value=cleaned)
    if (
        not allow_formula
        and isinstance(cleaned, str)
        and len(cleaned) > 1
        and cleaned.startswith("=")
    ):
        # 非公式单元格若以 '=' 开头（如注释 "=1表示有效"），显式标记为纯文本避免误当公式
        cell.data_type = "s"
    return cell


def _apply_header_style(ws: Any, headers: List[str], *, row_height: float = 34.0) -> None:
    ws.row_dimensions[1].height = row_height
    for col_idx, text in enumerate(headers, 1):
        cell = _write_cell(ws, 1, col_idx, text)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = _HEADER_ALIGN
        cell.border = _CELL_BORDER


def _is_auto_increment_default(default_val: Any) -> bool:
    s = str(default_val or "").strip().lower()
    if not s:
        return False
    return "nextval(" in s or "auto_increment" in s or "generated always as identity" in s


def build_cbhb_workbook_bytes(
    *,
    template_profile: str,
    schema_name: str,
    table_records: List[Dict[str, Any]],
    relations: List[Dict[str, Any]],
    schema_settings: Dict[str, Any],
) -> bytes:
    """精确生成渤海银行 5-Sheet 元数据登记模板 (.xlsx 字节流).

    Args:
        template_profile: 'PG' 或 'DWS'
        schema_name: 当前导出 Schema 名称
        table_records: 已融合库表元数据、治理配置、数标绑定、主键/业务主键/索引的有序表列表
        relations: 当前导出表涉及的外键关系列表
        schema_settings: Schema 级设置（含默认值及 include_non_pk_indexes / fill_extended_std_cols）
    """
    profile = "DWS" if str(template_profile or "").upper() == "DWS" else "PG"
    headers_map = DWS_HEADERS if profile == "DWS" else PG_HEADERS
    include_non_pk = bool(schema_settings.get("include_non_pk_indexes"))
    fill_ext_std = bool(schema_settings.get("fill_extended_std_cols"))
    default_designer = _clean_str(schema_settings.get("default_designer"))
    default_storage_mode = _clean_str(schema_settings.get("default_storage_mode")) or "A1"
    default_sec_level = _clean_str(schema_settings.get("default_security_level")) or "4"

    # 预处理子表外键列集合 (table_lower, col_lower)
    fk_col_set: Set[Tuple[str, str]] = set()
    exported_table_set = {str(t["table_name"]).lower() for t in table_records}
    active_relations: List[Dict[str, Any]] = []
    for rel in relations or []:
        ctbl = str(rel.get("child_table") or "").strip().lower()
        ptbl = str(rel.get("parent_table") or "").strip().lower()
        if ctbl in exported_table_set or ptbl in exported_table_set:
            active_relations.append(rel)
            for member in str(rel.get("child_key_members") or "").split(","):
                m_low = member.strip().lower()
                if m_low:
                    fk_col_set.add((ctbl, m_low))

    wb = openpyxl.Workbook()
    # 默认第一个 Sheet 改名为 目录
    ws_cat = wb.active
    ws_cat.title = SHEET_NAMES[0]
    ws_cols = wb.create_sheet(title=SHEET_NAMES[1])
    ws_idx = wb.create_sheet(title=SHEET_NAMES[2])
    ws_rel = wb.create_sheet(title=SHEET_NAMES[3])
    ws_subj = wb.create_sheet(title=SHEET_NAMES[4])

    # ==================================================================
    # 1. 目录 Sheet
    # ==================================================================
    _apply_header_style(ws_cat, headers_map["目录"], row_height=36.0 if profile == "DWS" else 28.0)
    ws_cat.freeze_panes = "A3"
    # Row 2: 固定超链接行 ['索引', '目录'] -> #'目录'!A1
    c_r2a = ws_cat.cell(row=2, column=1, value="索引")
    c_r2a.font = _BODY_FONT
    c_r2a.border = _CELL_BORDER
    c_r2b = ws_cat.cell(row=2, column=2, value="目录")
    c_r2b.hyperlink = Hyperlink(ref="B2", location="'目录'!A1")
    c_r2b.font = _LINK_FONT
    c_r2b.border = _CELL_BORDER

    for idx_t, rec in enumerate(table_records, 1):
        row_num = idx_t + 2
        cfg = rec.get("config") or {}
        t_cn = _clean_str(cfg.get("table_cn_name")) or _clean_str(rec.get("table_comment"))
        t_def = _clean_str(cfg.get("table_definition")) or t_cn
        t_name = _clean_str(rec.get("table_name"))
        t_sch = _clean_str(rec.get("schema_name")) or _clean_str(schema_name)
        id_val: Any = "=ROW()-2" if profile == "DWS" else idx_t

        row_vals = [
            "表",
            id_val,
            t_cn,
            t_name,
            t_sch,
            t_def,
            _clean_str(cfg.get("asset_catalog")),
            _clean_str(cfg.get("model_designer")) or default_designer,
            _clean_str(cfg.get("storage_mode")) or default_storage_mode,
            _clean_str(cfg.get("retention_period")),
            _clean_str(cfg.get("cleanup_method")),
            _clean_str(cfg.get("table_type")),
            _clean_str(cfg.get("master_replica_flag")),
            _clean_str(cfg.get("replica_source_system")) or None,
            _clean_str(cfg.get("replica_source_table")) or None,
            _clean_str(cfg.get("is_trade_log")) or "否",
            _clean_str(cfg.get("retention_policy")),
            _clean_str(cfg.get("trade_log_note")) or None,
        ]
        for ci, val in enumerate(row_vals, 1):
            cell = _write_cell(
                ws_cat,
                row_num,
                ci,
                val,
                allow_formula=(profile == "DWS" and ci == 2),
            )
            cell.font = _BODY_FONT
            cell.alignment = _CENTER_ALIGN if ci in (1, 2, 9, 13, 16) else _BODY_ALIGN
            cell.border = _CELL_BORDER

    # 末行：固定超链接行 ['列表', '所有字段'] -> #'所有字段'!A1
    last_cat_row = len(table_records) + 3
    c_la = ws_cat.cell(row=last_cat_row, column=1, value="列表")
    c_la.font = _BODY_FONT
    c_la.border = _CELL_BORDER
    c_lb = ws_cat.cell(row=last_cat_row, column=2, value="所有字段")
    c_lb.hyperlink = Hyperlink(ref=f"B{last_cat_row}", location="'所有字段'!A1")
    c_lb.font = _LINK_FONT
    c_lb.border = _CELL_BORDER

    for ci, w in COL_WIDTHS_CATALOG.items():
        ws_cat.column_dimensions[get_column_letter(ci)].width = w

    # ==================================================================
    # 2. 所有字段 Sheet
    # ==================================================================
    col_headers = headers_map["所有字段"]
    _apply_header_style(ws_cols, col_headers, row_height=42.0 if profile == "DWS" else 30.0)
    ws_cols.freeze_panes = "A2"

    field_row_idx = 1
    for rec in table_records:
        cfg = rec.get("config") or {}
        t_name = _clean_str(rec.get("table_name"))
        t_low = t_name.lower()
        t_sch = _clean_str(rec.get("schema_name")) or _clean_str(schema_name)
        t_cn = _clean_str(cfg.get("table_cn_name")) or _clean_str(rec.get("table_comment"))

        eff_pk_set = {str(c).lower() for c in (rec.get("effective_pk") or [])}
        eff_bpk_set = {str(c).lower() for c in (rec.get("effective_bpk") or [])}
        single_uk_cols: Set[str] = set()
        for uk in rec.get("unique_keys") or []:
            if isinstance(uk, list) and len(uk) == 1:
                single_uk_cols.add(str(uk[0]).lower())

        for col in rec.get("columns") or []:
            field_row_idx += 1
            cname = _clean_str(col.get("column_name"))
            clow = cname.lower()
            ov = col.get("override") or {}
            std_item = col.get("std_item") or {}
            std_code = _clean_str(col.get("std_code"))

            col_cn = (
                _clean_str(ov.get("col_cn_name"))
                or _clean_str(col.get("column_comment"))
                or _clean_str(col.get("cross_comment"))
                or _clean_str(std_item.get("cn_name"))
            )
            if profile == "PG":
                col_en = _clean_str(ov.get("col_en_name")) or cname
            else:
                col_en = _clean_str(ov.get("col_en_name")) or (
                    _clean_str(std_item.get("en_name")) if fill_ext_std else ""
                )
            data_type = _clean_str(
                format_column_data_type(
                    col.get("data_type"),
                    col.get("normalized_type"),
                    template_profile=profile,
                )
            )
            is_pk = clow in eff_pk_set
            ov_nn = _clean_str(ov.get("is_not_null_override")).upper()
            is_nn = (ov_nn == "Y") if ov_nn in ("Y", "N") else (bool(col.get("is_not_null")) or is_pk)
            ov_uq = _clean_str(ov.get("is_unique_override")).upper()
            is_uq = (ov_uq == "Y") if ov_uq in ("Y", "N") else (is_pk or clow in single_uk_cols)
            is_fk = (t_low, clow) in fk_col_set
            is_ai = _is_auto_increment_default(col.get("column_default"))
            default_v = sanitize_excel_cell(col.get("column_default"))
            if isinstance(default_v, str) and default_v.strip() == "":
                default_v = None

            col_def = (
                _clean_str(ov.get("col_definition"))
                or _clean_str(std_item.get("biz_definition"))
                or _clean_str(col.get("column_comment"))
                or col_cn
            )
            code_ref_type = _clean_str(ov.get("code_ref_type")) or "None"
            sec_level = (
                _clean_str(ov.get("security_level"))
                or _clean_str(std_item.get("security_level"))
                or default_sec_level
            )

            # 业务主键：当该表已配置业务主键或有主键时输出 Y/N，否则留空或 N
            if eff_bpk_set:
                bpk_val: Optional[str] = "Y" if clow in eff_bpk_set else "N"
            elif profile == "PG":
                bpk_val = "Y" if is_pk else "N"
            else:
                bpk_val = None

            # 扩展数标列（默认留空，按 fill_extended_std_cols 开关填充）
            std_name = _clean_str(std_item.get("cn_name")) or None if (fill_ext_std and std_code) else None
            std_ver = _clean_str(std_item.get("version_no")) or None if (fill_ext_std and std_code) else None
            enum_code = _clean_str(std_item.get("ref_code_no")) or None if (fill_ext_std and std_code) else None
            domain_nm = _clean_str(std_item.get("domain_name")) or None if (fill_ext_std and std_code) else None
            cat_l1 = _clean_str(std_item.get("cat_l1")) or None if (fill_ext_std and std_code) else None
            cat_l2 = _clean_str(std_item.get("cat_l2")) or None if (fill_ext_std and std_code) else None
            cat_l3 = _clean_str(std_item.get("cat_l3")) or None if (fill_ext_std and std_code) else None
            data_fmt = _clean_str(std_item.get("data_format")) or None if (fill_ext_std and std_code) else None

            if profile == "PG":
                row_vals = [
                    field_row_idx - 1,
                    t_sch,
                    t_cn,
                    t_name,
                    col_cn,
                    cname,
                    col_en,
                    data_type,
                    "Y" if is_pk else None,
                    "Y" if is_pk else None,  # 贴合 Model_4_PG.xlsx Col 10 非空(NOT NULL) 与 PK 同步
                    "Y" if is_uq else None,
                    "Y" if is_fk else None,
                    "Y" if is_ai else None,
                    default_v,
                    col_def,
                    std_code or None,
                    std_name,
                    std_ver,
                    enum_code,
                    code_ref_type,
                    None,
                    bpk_val,
                    domain_nm,
                    cat_l1,
                    cat_l2,
                    cat_l3,
                    sec_level,
                    None,
                    "Y" if is_nn else None,
                ]
            else:
                row_vals = [
                    "=ROW()-1",
                    t_sch,
                    t_cn,
                    t_name,
                    col_cn or None,
                    cname,
                    col_en or None,
                    data_fmt,
                    data_type,
                    "Y" if is_pk else None,
                    "Y" if is_nn else None,
                    "Y" if is_uq else None,
                    "Y" if is_fk else None,
                    "Y" if is_ai else None,
                    default_v,
                    col_def or None,
                    std_code or None,
                    std_name,
                    std_ver,
                    enum_code,
                    code_ref_type,
                    None,
                    bpk_val,
                    domain_nm,
                    cat_l1,
                    cat_l2,
                    cat_l3,
                    sec_level,
                ]

            for ci, val in enumerate(row_vals, 1):
                cell = _write_cell(
                    ws_cols,
                    field_row_idx,
                    ci,
                    val,
                    allow_formula=(profile == "DWS" and ci == 1),
                )
                cell.font = _BODY_FONT
                cell.border = _CELL_BORDER

    # 字段 Sheet 列宽
    for ci in range(1, len(col_headers) + 1):
        width = 14.0
        if ci in (3, 4, 5, 6, 7):
            width = 24.0
        elif ci in (8, 9):
            width = 16.0
        elif ci in (15, 16, 17):
            width = 26.0
        ws_cols.column_dimensions[get_column_letter(ci)].width = width

    # ==================================================================
    # 3. 索引 Sheet
    # ==================================================================
    _apply_header_style(ws_idx, headers_map["索引"], row_height=34.0 if profile == "DWS" else 28.0)
    ws_idx.freeze_panes = "A2"
    idx_seq = 0
    for rec in table_records:
        cfg = rec.get("config") or {}
        t_name = _clean_str(rec.get("table_name"))
        t_sch = _clean_str(rec.get("schema_name")) or _clean_str(schema_name)
        t_cn = _clean_str(cfg.get("table_cn_name")) or _clean_str(rec.get("table_comment"))
        eff_pk = [_clean_str(c) for c in (rec.get("effective_pk") or []) if _clean_str(c)]
        if eff_pk:
            idx_seq += 1
            pk_name = _clean_str(rec.get("pk_index_name")) or f"{t_name}_pkey"
            row_vals = [
                idx_seq,
                t_sch,
                t_cn,
                t_name,
                pk_name,
                "PrimaryKey",
                ",".join(eff_pk),
                "pk_%owner%_%keyid%",
                "Y",
                None,
                "表",
            ]
            for ci, val in enumerate(row_vals, 1):
                cell = _write_cell(ws_idx, idx_seq + 1, ci, val)
                cell.font = _BODY_FONT
                cell.border = _CELL_BORDER

        if include_non_pk:
            for extra_idx in rec.get("extra_indexes") or []:
                cols = [_clean_str(c) for c in (extra_idx.get("columns") or []) if _clean_str(c)]
                if not cols:
                    continue
                idx_seq += 1
                is_u = bool(extra_idx.get("is_unique"))
                row_vals = [
                    idx_seq,
                    t_sch,
                    t_cn,
                    t_name,
                    _clean_str(extra_idx.get("index_name")) or f"idx_{t_name}_{idx_seq}",
                    _clean_str(extra_idx.get("index_type")) or ("UniqueKey" if is_u else "NonUniqueKey"),
                    ",".join(cols),
                    None,
                    "Y" if is_u else "N",
                    None,
                    "表",
                ]
                for ci, val in enumerate(row_vals, 1):
                    cell = _write_cell(ws_idx, idx_seq + 1, ci, val)
                    cell.font = _BODY_FONT
                    cell.border = _CELL_BORDER

    for ci, w in COL_WIDTHS_INDEX.items():
        ws_idx.column_dimensions[get_column_letter(ci)].width = w

    # ==================================================================
    # 4. 关系 Sheet
    # ==================================================================
    rel_headers = headers_map["关系"]
    _apply_header_style(ws_rel, rel_headers, row_height=34.0 if profile == "DWS" else 28.0)
    ws_rel.freeze_panes = "A2"
    for r_idx, rel in enumerate(active_relations, 1):
        clean_schema = _clean_str(schema_name)
        if profile == "DWS":
            row_vals = [
                r_idx,
                _clean_str(rel.get("relation_name")),
                _clean_str(rel.get("relation_definition")) or None,
                _clean_str(rel.get("relation_desc")) or None,
                _clean_str(rel.get("assoc_type")) or "NonIdentifying",
                _clean_str(rel.get("parent_schema")) or clean_schema,
                _clean_str(rel.get("parent_table")),
                _clean_str(rel.get("parent_key")),
                _clean_str(rel.get("parent_key_type")) or "PrimaryKey",
                _clean_str(rel.get("parent_key_members")),
                _clean_str(rel.get("child_schema")) or clean_schema,
                _clean_str(rel.get("child_table")),
                _clean_str(rel.get("child_key_name")),
                _clean_str(rel.get("child_key_members")),
                _clean_str(rel.get("cardinality")) or "1:N",
                _clean_str(rel.get("uml_relation_type")) or None,
                _clean_str(rel.get("relation_type")) or "NonIdentifying",
                _clean_str(rel.get("sub_type")) or None,
            ]
        else:
            row_vals = [
                r_idx,
                _clean_str(rel.get("relation_name")),
                _clean_str(rel.get("relation_definition")) or None,
                _clean_str(rel.get("relation_desc")) or None,
                _clean_str(rel.get("assoc_type")) or "NonIdentifying",
                _clean_str(rel.get("parent_schema")) or clean_schema,
                _clean_str(rel.get("parent_table")),
                _clean_str(rel.get("parent_key")),
                _clean_str(rel.get("parent_key_type")) or "PrimaryKey",
                _clean_str(rel.get("parent_key_members")),
                _clean_str(rel.get("child_schema")) or clean_schema,
                _clean_str(rel.get("child_table")),
                _clean_str(rel.get("child_key_name")),
                _clean_str(rel.get("child_key_members")),
                _clean_str(rel.get("cardinality")) or "1:N",
                _clean_str(rel.get("relation_type")) or "NonIdentifying",
                _clean_str(rel.get("sub_type")) or None,
            ]
        for ci, val in enumerate(row_vals, 1):
            cell = _write_cell(ws_rel, r_idx + 1, ci, val)
            cell.font = _BODY_FONT
            cell.border = _CELL_BORDER

    for ci in range(1, len(rel_headers) + 1):
        ws_rel.column_dimensions[get_column_letter(ci)].width = 20.0

    # ==================================================================
    # 5. 主题域 Sheet（按确认方案始终仅保留表头，正文留空）
    # ==================================================================
    _apply_header_style(ws_subj, headers_map["主题域"], row_height=24.0)
    for ci in range(1, len(headers_map["主题域"]) + 1):
        ws_subj.column_dimensions[get_column_letter(ci)].width = 22.0

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ======================================================================
# 历史模板 Excel 回导解析（兼容 Model_4_PG.xlsx & Model_4_DWS.xlsx）
# ======================================================================
def _map_headers(ws: Any) -> Dict[str, int]:
    mapping: Dict[str, int] = {}
    for ci in range(1, ws.max_column + 1):
        norm = _norm_header(ws.cell(row=1, column=ci).value)
        if norm and norm not in mapping:
            mapping[norm] = ci
    return mapping


def _find_col(hmap: Dict[str, int], candidates: Tuple[str, ...]) -> Optional[int]:
    for cand in candidates:
        nc = _norm_header(cand)
        if nc in hmap:
            return hmap[nc]
    for cand in candidates:
        nc = _norm_header(cand)
        for k, idx in hmap.items():
            if nc in k:
                return idx
    return None


def parse_history_template_excel(content: bytes, filename: str = "") -> Dict[str, Any]:
    """解析现有 DDM Excel (Model_4_PG.xlsx / Model_4_DWS.xlsx)，提取治理配置、主键/业务主键、字段覆写、关系与新词条."""
    wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True, read_only=True)
    try:
        recognized_sheets = {"目录", "所有字段", "索引", "关系"}
        if not any(s in recognized_sheets for s in wb.sheetnames):
            raise ValueError(
                "未识别到渤海银行 DDM 模板工作表（需包含「目录」「所有字段」「索引」或「关系」Sheet）"
            )

        table_configs: Dict[str, Dict[str, Any]] = {}
        catalog_tkeys: Set[str] = set()
        detected_schemas: Set[str] = set()
        schema_by_table: Dict[str, str] = {}
        pk_from_fields: Dict[str, List[str]] = {}
        bpk_from_fields: Dict[str, List[str]] = {}
        pk_from_indexes: Dict[str, List[str]] = {}
        column_overrides: Dict[str, List[Dict[str, Any]]] = {}
        column_details: Dict[str, List[Dict[str, Any]]] = {}
        column_details_seen: Dict[str, Dict[str, int]] = {}
        relations: List[Dict[str, Any]] = []
        detected_profile = "UNKNOWN"
        vocab_additions: Dict[str, Set[str]] = {
            "asset_catalog": set(),
            "storage_mode": set(),
            "retention_period": set(),
            "cleanup_method": set(),
            "table_type": set(),
            "master_replica_flag": set(),
            "replica_source_system": set(),
            "is_trade_log": set(),
            "retention_policy": set(),
        }

        # 1. 目录 Sheet
        if "目录" in wb.sheetnames:
            ws_cat = wb["目录"]
            rows_iter = ws_cat.iter_rows(values_only=True)
            header_row = next(rows_iter, None) or ()
            hmap = {_norm_header(v): idx for idx, v in enumerate(header_row) if _norm_header(v)}

            def _g(row_vals: Tuple[Any, ...], *cands: str) -> str:
                for c in cands:
                    ci = hmap.get(_norm_header(c))
                    if ci is not None and ci < len(row_vals):
                        return _clean_str(row_vals[ci])
                return ""

            for row_vals in rows_iter:
                if not row_vals:
                    continue
                row_type = _g(row_vals, "类型")
                if row_type not in ("表", "视图", "Table", "View"):
                    continue
                tname = _g(row_vals, "名称")
                if not tname:
                    continue
                tkey = tname.lower()
                sch = _g(row_vals, "Schema")
                if sch:
                    detected_schemas.add(sch)
                    schema_by_table[tkey] = sch
                cfg: Dict[str, Any] = {
                    "table_name": tname,
                    "schema_name": sch,
                    "in_catalog": True,
                    "table_cn_name": _g(row_vals, "中文名"),
                    "table_definition": _g(row_vals, "定义(Definition)", "定义"),
                    "asset_catalog": _g(row_vals, "资产目录"),
                    "model_designer": _g(row_vals, "模型设计师"),
                    "storage_mode": normalize_vocab_value("storage_mode", _g(row_vals, "数据存储方式")),
                    "retention_period": normalize_vocab_value("retention_period", _g(row_vals, "数据存储期限")),
                    "cleanup_method": _g(row_vals, "数据清理方式"),
                    "table_type": _g(row_vals, "表类型"),
                    "master_replica_flag": _g(row_vals, "主副本标识"),
                    "replica_source_system": _g(row_vals, "副本数据来源系统"),
                    "replica_source_table": _g(row_vals, "副本数据来源数据表"),
                    "is_trade_log": _g(row_vals, "是否交易日志表"),
                    "retention_policy": _g(row_vals, "数据保留策略"),
                    "trade_log_note": _g(row_vals, "交易日志"),
                }
                table_configs[tkey] = cfg
                catalog_tkeys.add(tkey)
                for vk in vocab_additions:
                    val = cfg.get(vk, "")
                    if val:
                        vocab_additions[vk].add(val)

        # 2. 所有字段 Sheet（提取主键、业务主键与字段级明细）
        if "所有字段" in wb.sheetnames:
            ws_f = wb["所有字段"]
            rows_iter = ws_f.iter_rows(values_only=True)
            header_row = next(rows_iter, None) or ()
            hmap = {_norm_header(v): idx for idx, v in enumerate(header_row) if _norm_header(v)}

            if _norm_header("数据格式(Data Format)") in hmap or _norm_header("数据格式") in hmap:
                detected_profile = "DWS"
            elif _norm_header("非空(NOT [NULL])") in hmap and len(header_row) >= 29:
                detected_profile = "PG"
            elif len(header_row) == 28:
                detected_profile = "DWS"
            elif len(header_row) >= 29:
                detected_profile = "PG"

            def _idx_f(*cands: str) -> Optional[int]:
                for c in cands:
                    ci = hmap.get(_norm_header(c))
                    if ci is not None:
                        return ci
                return None

            def _cell_f(row_vals: Tuple[Any, ...], idx: Optional[int]) -> str:
                if idx is None or idx >= len(row_vals) or row_vals[idx] is None:
                    return ""
                return _clean_str(row_vals[idx])

            i_sch = _idx_f("Schema")
            i_tbl = _idx_f("表名(TablePhysicalName)", "表名")
            i_col = _idx_f("字段名(ColumnPhysicalName)", "字段名")
            i_col_cn = _idx_f("字段中文名(ColumnLogicalName)", "字段中文名")
            i_col_en = _idx_f("字段英文名(ColumnEnglishName)", "字段英文名")
            i_col_def = _idx_f("定义(Definition)", "定义")
            i_pk = _idx_f("主键(PK)", "主键")
            i_bpk = _idx_f("业务主键")
            i_sec = _idx_f("安全等级")
            i_code_ref = _idx_f("代码引用类型")

            if i_tbl is not None and i_col is not None:
                for row_vals in rows_iter:
                    if not row_vals or i_tbl >= len(row_vals) or i_col >= len(row_vals):
                        continue
                    tname = _cell_f(row_vals, i_tbl)
                    cname = _cell_f(row_vals, i_col)
                    if not tname or not cname:
                        continue
                    tkey = tname.lower()
                    sch = _cell_f(row_vals, i_sch)
                    if sch:
                        detected_schemas.add(sch)
                        schema_by_table.setdefault(tkey, sch)
                    if _cell_f(row_vals, i_pk).upper() == "Y":
                        lst = pk_from_fields.setdefault(tkey, [])
                        if cname not in lst:
                            lst.append(cname)
                    if _cell_f(row_vals, i_bpk).upper() == "Y":
                        lst = bpk_from_fields.setdefault(tkey, [])
                        if cname not in lst:
                            lst.append(cname)
                    sec = _cell_f(row_vals, i_sec)
                    code_ref = _cell_f(row_vals, i_code_ref)
                    if sec and sec != "4":
                        column_overrides.setdefault(tkey, []).append(
                            {"column_name": cname, "security_level": sec}
                        )

                    col_detail = {
                        "column_name": cname,
                        "col_cn_name": _cell_f(row_vals, i_col_cn),
                        "col_en_name": _cell_f(row_vals, i_col_en),
                        "col_definition": _cell_f(row_vals, i_col_def),
                        "security_level": sec,
                        "code_ref_type": code_ref,
                    }
                    ckey = cname.lower()
                    seen_map = column_details_seen.setdefault(tkey, {})
                    detail_list = column_details.setdefault(tkey, [])
                    if ckey in seen_map:
                        detail_list[seen_map[ckey]] = col_detail
                    else:
                        seen_map[ckey] = len(detail_list)
                        detail_list.append(col_detail)

        # 3. 索引 Sheet（补充 PrimaryKey 成员，兼容 DWS 模板所有字段未填 PK 的情况）
        if "索引" in wb.sheetnames:
            ws_i = wb["索引"]
            rows_iter = ws_i.iter_rows(values_only=True)
            header_row = next(rows_iter, None) or ()
            hmap = {_norm_header(v): idx for idx, v in enumerate(header_row) if _norm_header(v)}
            i_sch = hmap.get(_norm_header("Schema"))
            i_tbl = hmap.get(_norm_header("表名"))
            i_type = hmap.get(_norm_header("索引类型"))
            i_mem = hmap.get(_norm_header("索引成员"))
            if i_tbl is not None and i_mem is not None:
                for row_vals in rows_iter:
                    if not row_vals or i_tbl >= len(row_vals) or i_mem >= len(row_vals):
                        continue
                    itype = _clean_str(row_vals[i_type]) if (i_type is not None and i_type < len(row_vals)) else ""
                    if itype and itype.lower() != "primarykey":
                        continue
                    tname = _clean_str(row_vals[i_tbl])
                    members = [_clean_str(c) for c in _clean_str(row_vals[i_mem]).split(",") if _clean_str(c)]
                    if tname and members:
                        tkey = tname.lower()
                        pk_from_indexes[tkey] = members
                        if i_sch is not None and i_sch < len(row_vals):
                            sch = _clean_str(row_vals[i_sch])
                            if sch:
                                detected_schemas.add(sch)
                                schema_by_table.setdefault(tkey, sch)

        # 4. 关系 Sheet
        if "关系" in wb.sheetnames:
            ws_r = wb["关系"]
            rows_iter = ws_r.iter_rows(values_only=True)
            header_row = next(rows_iter, None) or ()
            hmap = {_norm_header(v): idx for idx, v in enumerate(header_row) if _norm_header(v)}
            if detected_profile == "UNKNOWN" and header_row:
                if _norm_header("UML关系类型") in hmap:
                    detected_profile = "DWS"
                elif len(header_row) >= 17:
                    detected_profile = "PG"

            def _gr(row_vals: Tuple[Any, ...], name: str) -> str:
                ci = hmap.get(_norm_header(name))
                if ci is not None and ci < len(row_vals) and row_vals[ci] is not None:
                    return _clean_str(row_vals[ci])
                return ""

            for row_vals in rows_iter:
                if not row_vals:
                    continue
                ptbl = _gr(row_vals, "父表名")
                ctbl = _gr(row_vals, "子表名")
                pmem = _gr(row_vals, "父键成员")
                cmem = _gr(row_vals, "子键成员")
                if not ptbl or not ctbl or not pmem or not cmem:
                    continue
                relations.append(
                    {
                        "relation_name": _gr(row_vals, "关系名称") or f"fk_{ctbl}_{ptbl}",
                        "relation_definition": _gr(row_vals, "关系定义"),
                        "relation_desc": _gr(row_vals, "关系说明"),
                        "assoc_type": _gr(row_vals, "关联类型") or "NonIdentifying",
                        "parent_schema": _gr(row_vals, "父表Schema"),
                        "parent_table": ptbl,
                        "parent_key": _gr(row_vals, "父键") or f"{ptbl}_pkey",
                        "parent_key_type": _gr(row_vals, "父键类型") or "PrimaryKey",
                        "parent_key_members": pmem,
                        "child_schema": _gr(row_vals, "子表Schema"),
                        "child_table": ctbl,
                        "child_key_name": _gr(row_vals, "子键名"),
                        "child_key_members": cmem,
                        "cardinality": _gr(row_vals, "关系基数") or "1:N",
                        "uml_relation_type": _gr(row_vals, "UML关系类型"),
                        "relation_type": _gr(row_vals, "关系类型") or "NonIdentifying",
                        "sub_type": _gr(row_vals, "子类型"),
                        "source_type": "IMPORTED",
                    }
                )

        # 合并主键与业务主键到 table_configs
        all_tkeys = (
            set(table_configs.keys())
            | set(pk_from_fields.keys())
            | set(bpk_from_fields.keys())
            | set(pk_from_indexes.keys())
        )
        for tkey in all_tkeys:
            cfg = table_configs.setdefault(
                tkey,
                {
                    "table_name": tkey,
                    "schema_name": schema_by_table.get(tkey, ""),
                    "in_catalog": False,
                },
            )
            if not cfg.get("schema_name") and tkey in schema_by_table:
                cfg["schema_name"] = schema_by_table[tkey]
            lpk = pk_from_fields.get(tkey) or pk_from_indexes.get(tkey) or []
            bpk = bpk_from_fields.get(tkey) or []
            if lpk:
                cfg["logical_pk"] = lpk
            if bpk:
                cfg["business_pk"] = bpk

        return {
            "filename": filename,
            "detected_profile": detected_profile,
            "detected_schemas": sorted(detected_schemas),
            "catalog_table_count": len(catalog_tkeys),
            "table_configs": table_configs,
            "column_overrides": column_overrides,
            "column_details": column_details,
            "relations": relations,
            "vocab_additions": {k: sorted(v) for k, v in vocab_additions.items() if v},
        }
    finally:
        wb.close()
