"""渤海银行 PG / DWS 双模板 Excel 精确导出与历史模板回导引擎 (excel_io.py)."""

from __future__ import annotations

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


def _norm_header(raw: Any) -> str:
    s = str(raw or "").strip()
    return re.sub(r"\s+", "", s).lower()


def _clean_str(val: Any) -> str:
    if val is None:
        return ""
    s = str(val).strip()
    return "" if s.lower() == "none" and not s else s


def _apply_header_style(ws: Any, headers: List[str], *, row_height: float = 34.0) -> None:
    ws.row_dimensions[1].height = row_height
    for col_idx, text in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_idx, value=text)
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
    default_designer = str(schema_settings.get("default_designer") or "").strip()
    default_storage_mode = str(schema_settings.get("default_storage_mode") or "A1").strip() or "A1"
    default_sec_level = str(schema_settings.get("default_security_level") or "4").strip() or "4"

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
        t_cn = str(cfg.get("table_cn_name") or rec.get("table_comment") or "").strip()
        t_def = str(cfg.get("table_definition") or t_cn).strip()
        t_name = str(rec.get("table_name") or "").strip()
        t_sch = str(rec.get("schema_name") or schema_name).strip()
        id_val: Any = "=ROW()-2" if profile == "DWS" else idx_t

        row_vals = [
            "表",
            id_val,
            t_cn,
            t_name,
            t_sch,
            t_def,
            str(cfg.get("asset_catalog") or "").strip(),
            str(cfg.get("model_designer") or default_designer).strip(),
            str(cfg.get("storage_mode") or default_storage_mode).strip(),
            str(cfg.get("retention_period") or "").strip(),
            str(cfg.get("cleanup_method") or "").strip(),
            str(cfg.get("table_type") or "").strip(),
            str(cfg.get("master_replica_flag") or "").strip(),
            str(cfg.get("replica_source_system") or "").strip() or None,
            str(cfg.get("replica_source_table") or "").strip() or None,
            str(cfg.get("is_trade_log") or "否").strip(),
            str(cfg.get("retention_policy") or "").strip(),
            str(cfg.get("trade_log_note") or "").strip() or None,
        ]
        for ci, val in enumerate(row_vals, 1):
            cell = ws_cat.cell(row=row_num, column=ci, value=val)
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
        t_name = str(rec.get("table_name") or "").strip()
        t_low = t_name.lower()
        t_sch = str(rec.get("schema_name") or schema_name).strip()
        t_cn = str(cfg.get("table_cn_name") or rec.get("table_comment") or "").strip()

        eff_pk_set = {str(c).lower() for c in (rec.get("effective_pk") or [])}
        eff_bpk_set = {str(c).lower() for c in (rec.get("effective_bpk") or [])}
        single_uk_cols: Set[str] = set()
        for uk in rec.get("unique_keys") or []:
            if isinstance(uk, list) and len(uk) == 1:
                single_uk_cols.add(str(uk[0]).lower())

        for col in rec.get("columns") or []:
            field_row_idx += 1
            cname = str(col.get("column_name") or "").strip()
            clow = cname.lower()
            ov = col.get("override") or {}
            std_item = col.get("std_item") or {}
            std_code = str(col.get("std_code") or "").strip()

            col_cn = (
                str(ov.get("col_cn_name") or "").strip()
                or str(col.get("column_comment") or "").strip()
                or str(col.get("cross_comment") or "").strip()
                or str(std_item.get("cn_name") or "").strip()
            )
            if profile == "PG":
                col_en = str(ov.get("col_en_name") or "").strip() or cname
            else:
                col_en = str(ov.get("col_en_name") or "").strip() or (
                    str(std_item.get("en_name") or "").strip() if fill_ext_std else ""
                )
            data_type = str(col.get("normalized_type") or col.get("data_type") or "").strip()
            is_pk = clow in eff_pk_set
            ov_nn = str(ov.get("is_not_null_override") or "").strip().upper()
            is_nn = (ov_nn == "Y") if ov_nn in ("Y", "N") else (bool(col.get("is_not_null")) or is_pk)
            ov_uq = str(ov.get("is_unique_override") or "").strip().upper()
            is_uq = (ov_uq == "Y") if ov_uq in ("Y", "N") else (is_pk or clow in single_uk_cols)
            is_fk = (t_low, clow) in fk_col_set
            is_ai = _is_auto_increment_default(col.get("column_default"))
            default_v = col.get("column_default")
            if default_v is not None and str(default_v).strip() == "":
                default_v = None

            col_def = (
                str(ov.get("col_definition") or "").strip()
                or str(std_item.get("biz_definition") or "").strip()
                or str(col.get("column_comment") or "").strip()
                or col_cn
            )
            code_ref_type = str(ov.get("code_ref_type") or "").strip() or "None"
            sec_level = (
                str(ov.get("security_level") or "").strip()
                or str(std_item.get("security_level") or "").strip()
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
            std_name = str(std_item.get("cn_name") or "").strip() or None if (fill_ext_std and std_code) else None
            std_ver = str(std_item.get("version_no") or "").strip() or None if (fill_ext_std and std_code) else None
            enum_code = str(std_item.get("ref_code_no") or "").strip() or None if (fill_ext_std and std_code) else None
            domain_nm = str(std_item.get("domain_name") or "").strip() or None if (fill_ext_std and std_code) else None
            cat_l1 = str(std_item.get("cat_l1") or "").strip() or None if (fill_ext_std and std_code) else None
            cat_l2 = str(std_item.get("cat_l2") or "").strip() or None if (fill_ext_std and std_code) else None
            cat_l3 = str(std_item.get("cat_l3") or "").strip() or None if (fill_ext_std and std_code) else None
            data_fmt = str(std_item.get("data_format") or "").strip() or None if (fill_ext_std and std_code) else None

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
                cell = ws_cols.cell(row=field_row_idx, column=ci, value=val)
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
        t_name = str(rec.get("table_name") or "").strip()
        t_sch = str(rec.get("schema_name") or schema_name).strip()
        t_cn = str(cfg.get("table_cn_name") or rec.get("table_comment") or "").strip()
        eff_pk = list(rec.get("effective_pk") or [])
        if eff_pk:
            idx_seq += 1
            pk_name = str(rec.get("pk_index_name") or "").strip() or f"{t_name}_pkey"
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
                cell = ws_idx.cell(row=idx_seq + 1, column=ci, value=val)
                cell.font = _BODY_FONT
                cell.border = _CELL_BORDER

        if include_non_pk:
            for extra_idx in rec.get("extra_indexes") or []:
                cols = [str(c).strip() for c in (extra_idx.get("columns") or []) if str(c).strip()]
                if not cols:
                    continue
                idx_seq += 1
                is_u = bool(extra_idx.get("is_unique"))
                row_vals = [
                    idx_seq,
                    t_sch,
                    t_cn,
                    t_name,
                    str(extra_idx.get("index_name") or f"idx_{t_name}_{idx_seq}"),
                    str(extra_idx.get("index_type") or ("UniqueKey" if is_u else "NonUniqueKey")),
                    ",".join(cols),
                    None,
                    "Y" if is_u else "N",
                    None,
                    "表",
                ]
                for ci, val in enumerate(row_vals, 1):
                    cell = ws_idx.cell(row=idx_seq + 1, column=ci, value=val)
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
        if profile == "DWS":
            row_vals = [
                r_idx,
                rel.get("relation_name") or "",
                rel.get("relation_definition") or None,
                rel.get("relation_desc") or None,
                rel.get("assoc_type") or "NonIdentifying",
                rel.get("parent_schema") or schema_name,
                rel.get("parent_table") or "",
                rel.get("parent_key") or "",
                rel.get("parent_key_type") or "PrimaryKey",
                rel.get("parent_key_members") or "",
                rel.get("child_schema") or schema_name,
                rel.get("child_table") or "",
                rel.get("child_key_name") or "",
                rel.get("child_key_members") or "",
                rel.get("cardinality") or "1:N",
                rel.get("uml_relation_type") or None,
                rel.get("relation_type") or "NonIdentifying",
                rel.get("sub_type") or None,
            ]
        else:
            row_vals = [
                r_idx,
                rel.get("relation_name") or "",
                rel.get("relation_definition") or None,
                rel.get("relation_desc") or None,
                rel.get("assoc_type") or "NonIdentifying",
                rel.get("parent_schema") or schema_name,
                rel.get("parent_table") or "",
                rel.get("parent_key") or "",
                rel.get("parent_key_type") or "PrimaryKey",
                rel.get("parent_key_members") or "",
                rel.get("child_schema") or schema_name,
                rel.get("child_table") or "",
                rel.get("child_key_name") or "",
                rel.get("child_key_members") or "",
                rel.get("cardinality") or "1:N",
                rel.get("relation_type") or "NonIdentifying",
                rel.get("sub_type") or None,
            ]
        for ci, val in enumerate(row_vals, 1):
            cell = ws_rel.cell(row=r_idx + 1, column=ci, value=val)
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
    """解析历史填写的 Model_4_PG.xlsx / Model_4_DWS.xlsx，提取治理配置、主键/业务主键、关系与新词条."""
    wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True, read_only=True)
    try:
        table_configs: Dict[str, Dict[str, Any]] = {}
        pk_from_fields: Dict[str, List[str]] = {}
        bpk_from_fields: Dict[str, List[str]] = {}
        pk_from_indexes: Dict[str, List[str]] = {}
        column_overrides: Dict[str, List[Dict[str, Any]]] = {}
        relations: List[Dict[str, Any]] = []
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
                        v = row_vals[ci]
                        return "" if v is None else str(v).strip()
                return ""

            for row_vals in rows_iter:
                if not row_vals:
                    continue
                row_type = _g(row_vals, "类型")
                if row_type != "表":
                    continue
                tname = _g(row_vals, "名称")
                if not tname:
                    continue
                tkey = tname.lower()
                cfg: Dict[str, Any] = {
                    "table_name": tname,
                    "schema_name": _g(row_vals, "Schema"),
                    "table_cn_name": _g(row_vals, "中文名"),
                    "table_definition": _g(row_vals, "定义(Definition)", "定义"),
                    "asset_catalog": _g(row_vals, "资产目录"),
                    "model_designer": _g(row_vals, "模型设计师"),
                    "storage_mode": _g(row_vals, "数据存储方式"),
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
                for vk in vocab_additions:
                    val = cfg.get(vk, "")
                    if val:
                        vocab_additions[vk].add(val)

        # 2. 所有字段 Sheet（提取主键、业务主键与非默认安全等级）
        if "所有字段" in wb.sheetnames:
            ws_f = wb["所有字段"]
            rows_iter = ws_f.iter_rows(values_only=True)
            header_row = next(rows_iter, None) or ()
            hmap = {_norm_header(v): idx for idx, v in enumerate(header_row) if _norm_header(v)}

            def _idx_f(*cands: str) -> Optional[int]:
                for c in cands:
                    ci = hmap.get(_norm_header(c))
                    if ci is not None:
                        return ci
                return None

            i_tbl = _idx_f("表名(TablePhysicalName)", "表名")
            i_col = _idx_f("字段名(ColumnPhysicalName)", "字段名")
            i_pk = _idx_f("主键(PK)", "主键")
            i_bpk = _idx_f("业务主键")
            i_sec = _idx_f("安全等级")

            if i_tbl is not None and i_col is not None:
                for row_vals in rows_iter:
                    if not row_vals or i_tbl >= len(row_vals) or i_col >= len(row_vals):
                        continue
                    tname = str(row_vals[i_tbl] or "").strip()
                    cname = str(row_vals[i_col] or "").strip()
                    if not tname or not cname:
                        continue
                    tkey = tname.lower()
                    if i_pk is not None and i_pk < len(row_vals):
                        if str(row_vals[i_pk] or "").strip().upper() == "Y":
                            lst = pk_from_fields.setdefault(tkey, [])
                            if cname not in lst:
                                lst.append(cname)
                    if i_bpk is not None and i_bpk < len(row_vals):
                        if str(row_vals[i_bpk] or "").strip().upper() == "Y":
                            lst = bpk_from_fields.setdefault(tkey, [])
                            if cname not in lst:
                                lst.append(cname)
                    if i_sec is not None and i_sec < len(row_vals):
                        sec = str(row_vals[i_sec] or "").strip()
                        if sec and sec != "4":
                            column_overrides.setdefault(tkey, []).append(
                                {"column_name": cname, "security_level": sec}
                            )

        # 3. 索引 Sheet（补充 PrimaryKey 成员，兼容 DWS 模板所有字段未填 PK 的情况）
        if "索引" in wb.sheetnames:
            ws_i = wb["索引"]
            rows_iter = ws_i.iter_rows(values_only=True)
            header_row = next(rows_iter, None) or ()
            hmap = {_norm_header(v): idx for idx, v in enumerate(header_row) if _norm_header(v)}
            i_tbl = hmap.get(_norm_header("表名"))
            i_type = hmap.get(_norm_header("索引类型"))
            i_mem = hmap.get(_norm_header("索引成员"))
            if i_tbl is not None and i_mem is not None:
                for row_vals in rows_iter:
                    if not row_vals or i_tbl >= len(row_vals) or i_mem >= len(row_vals):
                        continue
                    itype = str(row_vals[i_type] or "").strip() if (i_type is not None and i_type < len(row_vals)) else ""
                    if itype and itype.lower() != "primarykey":
                        continue
                    tname = str(row_vals[i_tbl] or "").strip()
                    members = [c.strip() for c in str(row_vals[i_mem] or "").split(",") if c.strip()]
                    if tname and members:
                        pk_from_indexes[tname.lower()] = members

        # 4. 关系 Sheet
        if "关系" in wb.sheetnames:
            ws_r = wb["关系"]
            rows_iter = ws_r.iter_rows(values_only=True)
            header_row = next(rows_iter, None) or ()
            hmap = {_norm_header(v): idx for idx, v in enumerate(header_row) if _norm_header(v)}

            def _gr(row_vals: Tuple[Any, ...], name: str) -> str:
                ci = hmap.get(_norm_header(name))
                if ci is not None and ci < len(row_vals) and row_vals[ci] is not None:
                    return str(row_vals[ci]).strip()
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
        all_tkeys = set(table_configs.keys()) | set(pk_from_fields.keys()) | set(bpk_from_fields.keys()) | set(pk_from_indexes.keys())
        for tkey in all_tkeys:
            cfg = table_configs.setdefault(tkey, {"table_name": tkey})
            lpk = pk_from_fields.get(tkey) or pk_from_indexes.get(tkey) or []
            bpk = bpk_from_fields.get(tkey) or []
            if lpk:
                cfg["logical_pk"] = lpk
            if bpk:
                cfg["business_pk"] = bpk

        return {
            "filename": filename,
            "table_configs": table_configs,
            "column_overrides": column_overrides,
            "relations": relations,
            "vocab_additions": {k: sorted(v) for k, v in vocab_additions.items() if v},
        }
    finally:
        wb.close()
