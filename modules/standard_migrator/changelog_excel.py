"""Data.O.G 单库落标贯标 — 美观可编辑 5-Sheet 变更日志 Excel 生成引擎.

五页黄金结构（默认首屏激活「变更总览」）：
1. 变更总览：管理汇报/上线评审首页，KPI 动态公式（含初始缓存值）+ 按表汇总超链接直达明细
2. 有效变更清单：核心人工编辑页，净变更折叠、数据区零合并单元格、单元格级差异高亮、人工协作下拉+条件格式，支持编辑后直接回导复放
3. 变更日志台账：全量不可变审计流水（修正 ROLLBACK 状态为「已执行回滚」，已回滚记录灰字删除线）
4. DDL与回滚脚本：正向 DDL 与逆向回滚 SQL 独立成页（等宽字体 + 动态行高）
5. Checkpoint快照：还原点台账（含其后生效变更数与风险构成）
"""

from __future__ import annotations

import io
import math
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import openpyxl
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.hyperlink import Hyperlink

from core.platform.excel_io import (
    sanitize_excel_cell,
    sanitize_excel_sheet_title,
)

ALL_SHEET_KEYS = ("overview", "effective", "audit", "ddl", "checkpoints")

SHEET_TITLE_OVERVIEW = "变更总览"
SHEET_TITLE_EFFECTIVE = "有效变更清单"
SHEET_TITLE_AUDIT = "变更日志台账"
SHEET_TITLE_DDL = "DDL与回滚脚本"
SHEET_TITLE_CHECKPOINTS = "Checkpoint快照"

_MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

_FONT_CN = "Microsoft YaHei"
_FONT_MONO = "Consolas"

_THIN_BORDER_SIDE = Side(style="thin", color="E2E8F0")
_MED_GROUP_TOP = Side(style="medium", color="94A3B8")
_MED_COLLAB_LEFT = Side(style="medium", color="0D9488")
_HEADER_BOTTOM_SIDE = Side(style="medium", color="CBD5E1")
_CARD_BORDER_SIDE = Side(style="thin", color="CBD5E1")

_RISK_META: Dict[str, Tuple[str, str, str]] = {
    # risk_level -> (label, bg_hex, fg_hex)
    "L1": ("L1 改名", "FEE2E2", "B91C1C"),
    "L2": ("L2 转类型", "FEF3C7", "B45309"),
    "L3": ("L3 缩精度", "FEF9C3", "A16207"),
    "L4": ("L4 安全", "DCFCE7", "15803D"),
}


def strategy_cn(strategy: str) -> str:
    s = str(strategy or "").strip().upper()
    if s == "TABLE_REBUILD":
        return "保序重建"
    if s == "BACKUP_SWAP":
        return "备份切回"
    if s == "REVERSE_ALTER":
        return "逆向 DDL"
    if s == "DIRECT_ALTER":
        return "原地 ALTER"
    return s or "原地 ALTER"


def _display_width(text: Any) -> float:
    s = str(text or "")
    if not s:
        return 0.0
    max_line = 0.0
    for line in s.splitlines() or [s]:
        w = 0.0
        for ch in line:
            ea = unicodedata.east_asian_width(ch)
            w += 2.0 if ea in ("W", "F") else 1.0
        if w > max_line:
            max_line = w
    return max_line


def _estimate_row_height(
    text_width_pairs: Sequence[Tuple[Any, float]],
    *,
    min_h: float = 22.0,
    line_h: float = 15.0,
    max_h: float = 180.0,
) -> float:
    max_lines = 1
    for val, col_w in text_width_pairs:
        txt = str(val or "")
        if not txt:
            continue
        eff_w = max(8.0, float(col_w) - 2.0)
        lines = 0
        for raw_line in txt.splitlines() or [""]:
            lw = _display_width(raw_line)
            lines += max(1, int(math.ceil(lw / eff_w))) if lw > 0 else 1
        if lines > max_lines:
            max_lines = lines
    return min(max_h, max(min_h, max_lines * line_h + 7.0))


def _auto_fit_columns(
    ws: Any,
    col_bounds: Sequence[Tuple[float, float]],
    *,
    header_row: int = 1,
    max_sample_rows: int = 500,
) -> List[float]:
    widths: List[float] = []
    max_row = min(ws.max_row, header_row + max_sample_rows)
    for c_idx, (min_w, max_w) in enumerate(col_bounds, start=1):
        best = min_w
        for r_idx in range(header_row, max_row + 1):
            val = ws.cell(row=r_idx, column=c_idx).value
            if val is None:
                continue
            s = str(val)
            if s.startswith("="):
                continue
            w = _display_width(s) + 3.5
            if w > best:
                best = w
        final_w = min(max_w, max(min_w, round(best, 1)))
        ws.column_dimensions[get_column_letter(c_idx)].width = final_w
        widths.append(final_w)
    return widths


def _configure_print_landscape(ws: Any, *, title_rows: Optional[str] = None) -> None:
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    if title_rows:
        ws.print_title_rows = title_rows


def _patch_formula_cached_values(
    xlsx_bytes: bytes,
    cached_cells: Dict[str, Any],
    *,
    sheet_xml_path: str = "xl/worksheets/sheet1.xml",
) -> bytes:
    """为已知初值的汇总公式单元格补写 OOXML <v> 缓存值，兼顾 Excel/WPS 重算与预览器直显."""
    if not cached_cells:
        return xlsx_bytes
    try:
        ET.register_namespace("", _MAIN_NS)
        ET.register_namespace("r", _REL_NS)
        in_buf = io.BytesIO(xlsx_bytes)
        out_buf = io.BytesIO()
        with zipfile.ZipFile(in_buf, "r") as zin, zipfile.ZipFile(
            out_buf, "w", compression=zipfile.ZIP_DEFLATED
        ) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == sheet_xml_path:
                    root = ET.fromstring(data)
                    c_tag = f"{{{_MAIN_NS}}}c"
                    f_tag = f"{{{_MAIN_NS}}}f"
                    v_tag = f"{{{_MAIN_NS}}}v"
                    for c_el in root.iter(c_tag):
                        ref = c_el.attrib.get("r", "")
                        if ref not in cached_cells:
                            continue
                        if c_el.find(f_tag) is None:
                            continue
                        v_el = c_el.find(v_tag)
                        if v_el is None:
                            v_el = ET.SubElement(c_el, v_tag)
                        v_el.text = str(cached_cells[ref])
                    data = ET.tostring(root, encoding="utf-8", xml_declaration=True)
                zout.writestr(item, data)
        return out_buf.getvalue()
    except Exception:
        return xlsx_bytes


def _risk_display(level: str) -> Tuple[str, str, str]:
    lvl = str(level or "L4").strip().upper()
    return _RISK_META.get(lvl, (lvl or "L4 安全", "DCFCE7", "15803D"))


def _make_border(
    *,
    top: Side = _THIN_BORDER_SIDE,
    bottom: Side = _THIN_BORDER_SIDE,
    left: Side = _THIN_BORDER_SIDE,
    right: Side = _THIN_BORDER_SIDE,
) -> Border:
    return Border(top=top, bottom=bottom, left=left, right=right)


def _normalize_sheet_set(include_sheets: Optional[Iterable[str]]) -> Set[str]:
    if not include_sheets:
        return set(ALL_SHEET_KEYS)
    normalized = {str(s or "").strip().lower() for s in include_sheets if str(s or "").strip()}
    valid = normalized & set(ALL_SHEET_KEYS)
    return valid if valid else set(ALL_SHEET_KEYS)


def _build_table_summary_rows(
    effective_rows: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """按 (connection_id, schema_name, table_name) 聚合按表汇总，并记录在 Sheet 2 的首行号."""
    by_key: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    order: List[Tuple[str, str, str]] = []
    for idx, row in enumerate(effective_rows, start=3):  # Sheet 2 数据从第 3 行开始
        cid = str(row.get("connection_id") or "")
        sch = str(row.get("schema_name") or "public")
        tbl = str(row.get("table_name") or "")
        key = (cid, sch.lower(), tbl.lower())
        entry = by_key.get(key)
        if entry is None:
            entry = {
                "connection_name": row.get("connection_name") or cid or "-",
                "schema_name": sch,
                "table_name": tbl,
                "table_comment": row.get("table_comment") or "",
                "field_count": 0,
                "rename_count": 0,
                "type_count": 0,
                "comment_count": 0,
                "highest_risk_rank": 9,
                "highest_risk_level": "L4",
                "latest_change_at": "",
                "first_effective_row": idx,
            }
            by_key[key] = entry
            order.append(key)
        entry["field_count"] += 1
        if row.get("name_changed"):
            entry["rename_count"] += 1
        if row.get("type_changed"):
            entry["type_count"] += 1
        if row.get("comment_changed"):
            entry["comment_count"] += 1
        rk = int(row.get("risk_rank") or 4)
        if rk < entry["highest_risk_rank"]:
            entry["highest_risk_rank"] = rk
            entry["highest_risk_level"] = str(row.get("risk_level") or "L4").upper()
        ts = str(row.get("latest_change_at") or "")
        if ts > entry["latest_change_at"]:
            entry["latest_change_at"] = ts
        if not entry["table_comment"] and row.get("table_comment"):
            entry["table_comment"] = row["table_comment"]
    return [by_key[k] for k in order]


def _write_overview_sheet(
    ws: Any,
    *,
    effective_rows: Sequence[Dict[str, Any]],
    table_summaries: Sequence[Dict[str, Any]],
    meta: Dict[str, Any],
    has_effective_sheet: bool,
) -> Dict[str, Any]:
    """填充 Sheet 1「变更总览」并返回公式初始缓存值映射."""
    ws.sheet_properties.tabColor = "1E293B"
    ws.views.sheetView[0].showGridLines = False

    total_tables = len(table_summaries)
    total_fields = len(effective_rows)
    risk_counts = {"L1": 0, "L2": 0, "L3": 0, "L4": 0}
    for r in effective_rows:
        lvl = str(r.get("risk_level") or "L4").upper()
        if lvl in risk_counts:
            risk_counts[lvl] += 1

    # Row 1-2: 顶部深石板横幅 (A1:K2)
    ws.merge_cells("A1:K1")
    ws.merge_cells("A2:K2")
    banner_fill = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
    sub_banner_fill = PatternFill(start_color="334155", end_color="334155", fill_type="solid")
    for c_idx in range(1, 12):
        ws.cell(row=1, column=c_idx).fill = banner_fill
        ws.cell(row=2, column=c_idx).fill = sub_banner_fill

    c_title = ws.cell(row=1, column=1, value="Data.O.G 落标变更清单与审计总览")
    c_title.font = Font(name=_FONT_CN, size=14, bold=True, color="FFFFFF")
    c_title.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[1].height = 34

    meta_parts = [
        f"工作区：{meta.get('workspace_name') or '默认工作区'}",
        f"数据源：{meta.get('connection_label') or '全部数据源'}",
        f"基准还原点：{meta.get('checkpoint_label') or '全部历史'}",
        f"导出范围：{meta.get('scope_label') or '全部记录'}",
        f"生成时间：{meta.get('exported_at') or ''}",
    ]
    c_sub = ws.cell(row=2, column=1, value=sanitize_excel_cell("   |   ".join(meta_parts)))
    c_sub.font = Font(name=_FONT_CN, size=9.5, color="E2E8F0")
    c_sub.alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws.row_dimensions[2].height = 22
    ws.row_dimensions[3].height = 10

    # Row 4-5: 6 格高留白 KPI 卡片（分布在 A-K 11 列上）
    kpi_specs = [
        # (start_col, end_col, label, formula_or_val, cached_int, bg_hex, fg_hex)
        (1, 2, "涉及表数", total_tables, None, "F8FAFC", "0F172A"),
        (
            3,
            4,
            "净变更字段",
            f"=COUNTA('{SHEET_TITLE_EFFECTIVE}'!$D$3:$D$50000)" if has_effective_sheet else total_fields,
            total_fields if has_effective_sheet else None,
            "EFF6FF",
            "1D4ED8",
        ),
        (
            5,
            6,
            "L1 改名（高危）",
            f'=COUNTIF(\'{SHEET_TITLE_EFFECTIVE}\'!$M$3:$M$50000,"L1*")' if has_effective_sheet else risk_counts["L1"],
            risk_counts["L1"] if has_effective_sheet else None,
            "FEF2F2",
            "B91C1C",
        ),
        (
            7,
            7,
            "L2 转类型",
            f'=COUNTIF(\'{SHEET_TITLE_EFFECTIVE}\'!$M$3:$M$50000,"L2*")' if has_effective_sheet else risk_counts["L2"],
            risk_counts["L2"] if has_effective_sheet else None,
            "FFFBEB",
            "B45309",
        ),
        (
            8,
            9,
            "L3 缩精度",
            f'=COUNTIF(\'{SHEET_TITLE_EFFECTIVE}\'!$M$3:$M$50000,"L3*")' if has_effective_sheet else risk_counts["L3"],
            risk_counts["L3"] if has_effective_sheet else None,
            "FEFCE8",
            "A16207",
        ),
        (
            10,
            11,
            "L4 安全变更",
            f'=COUNTIF(\'{SHEET_TITLE_EFFECTIVE}\'!$M$3:$M$50000,"L4*")' if has_effective_sheet else risk_counts["L4"],
            risk_counts["L4"] if has_effective_sheet else None,
            "F0FDF4",
            "15803D",
        ),
    ]

    cached_cells: Dict[str, Any] = {}
    ws.row_dimensions[4].height = 20
    ws.row_dimensions[5].height = 30
    ws.row_dimensions[6].height = 12

    for sc, ec, label, val, cached, bg_hex, fg_hex in kpi_specs:
        if ec > sc:
            ws.merge_cells(start_row=4, start_column=sc, end_row=4, end_column=ec)
            ws.merge_cells(start_row=5, start_column=sc, end_row=5, end_column=ec)
        fill = PatternFill(start_color=bg_hex, end_color=bg_hex, fill_type="solid")
        for r_i in (4, 5):
            for c_i in range(sc, ec + 1):
                cell = ws.cell(row=r_i, column=c_i)
                cell.fill = fill
                cell.border = Border(
                    top=_CARD_BORDER_SIDE if r_i == 4 else None,
                    bottom=_CARD_BORDER_SIDE if r_i == 5 else None,
                    left=_CARD_BORDER_SIDE if c_i == sc else None,
                    right=_CARD_BORDER_SIDE if c_i == ec else None,
                )
        lbl_cell = ws.cell(row=4, column=sc, value=label)
        lbl_cell.font = Font(name=_FONT_CN, size=9, bold=True, color="475569")
        lbl_cell.alignment = Alignment(horizontal="center", vertical="bottom")

        val_cell = ws.cell(row=5, column=sc, value=val)
        val_cell.font = Font(name=_FONT_MONO, size=18, bold=True, color=fg_hex)
        val_cell.alignment = Alignment(horizontal="center", vertical="center")
        val_cell.number_format = "#,##0"
        if cached is not None:
            cached_cells[f"{get_column_letter(sc)}5"] = int(cached)

    # Row 7: 按表汇总区标题
    ws.merge_cells("A7:K7")
    sec_cell = ws.cell(
        row=7,
        column=1,
        value="按表变更汇总（点击表名可直达「有效变更清单」对应首行）" if has_effective_sheet else "按表变更汇总",
    )
    sec_cell.font = Font(name=_FONT_CN, size=11, bold=True, color="1E293B")
    sec_cell.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[7].height = 24

    # Row 8: 汇总表头
    sum_headers = [
        "序号",
        "数据源",
        "模式名",
        "表名",
        "表中文名",
        "净变更字段数",
        "改名",
        "改类型",
        "改注释",
        "最高危险等级",
        "最近变更时间",
    ]
    th_fill = PatternFill(start_color="334155", end_color="334155", fill_type="solid")
    th_font = Font(name=_FONT_CN, size=10, bold=True, color="FFFFFF")
    ws.row_dimensions[8].height = 26
    for c_idx, h in enumerate(sum_headers, start=1):
        cell = ws.cell(row=8, column=c_idx, value=h)
        cell.fill = th_fill
        cell.font = th_font
        cell.alignment = Alignment(
            horizontal="center" if c_idx in (1, 6, 7, 8, 9, 10) else "left",
            vertical="center",
        )
        cell.border = _make_border(bottom=_HEADER_BOTTOM_SIDE)

    # Row 9+: 按表数据
    zebra_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    white_fill = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
    cur_row = 9
    if table_summaries:
        for idx, ts in enumerate(table_summaries, start=1):
            r_fill = zebra_fill if idx % 2 == 0 else white_fill
            risk_lbl, r_bg, r_fg = _risk_display(ts["highest_risk_level"])
            vals = [
                idx,
                sanitize_excel_cell(ts["connection_name"]),
                sanitize_excel_cell(ts["schema_name"]),
                sanitize_excel_cell(ts["table_name"]),
                sanitize_excel_cell(ts["table_comment"]),
                int(ts["field_count"]),
                int(ts["rename_count"]),
                int(ts["type_count"]),
                int(ts["comment_count"]),
                risk_lbl,
                sanitize_excel_cell(ts["latest_change_at"]),
            ]
            for c_idx, v in enumerate(vals, start=1):
                cell = ws.cell(row=cur_row, column=c_idx, value=v)
                cell.fill = r_fill
                cell.border = _make_border()
                if c_idx in (3, 4):
                    cell.font = Font(name=_FONT_MONO, size=9.5, color="0F172A")
                elif c_idx in (1, 6, 7, 8, 9):
                    cell.font = Font(name=_FONT_MONO, size=9.5, color="334155")
                else:
                    cell.font = Font(name=_FONT_CN, size=10, color="0F172A")
                cell.alignment = Alignment(
                    horizontal="center" if c_idx in (1, 6, 7, 8, 9, 10) else "left",
                    vertical="center",
                )
                if c_idx == 4 and has_effective_sheet and ts.get("first_effective_row"):
                    cell.hyperlink = Hyperlink(
                        ref=cell.coordinate,
                        location=f"'{SHEET_TITLE_EFFECTIVE}'!D{ts['first_effective_row']}",
                    )
                    cell.font = Font(name=_FONT_MONO, size=9.5, color="0071E3", underline="single", bold=True)
                elif c_idx == 10:
                    cell.fill = PatternFill(start_color=r_bg, end_color=r_bg, fill_type="solid")
                    cell.font = Font(name=_FONT_CN, size=9.5, bold=True, color=r_fg)
            ws.row_dimensions[cur_row].height = 22
            cur_row += 1
    else:
        ws.merge_cells(start_row=cur_row, start_column=1, end_row=cur_row, end_column=11)
        empty_c = ws.cell(row=cur_row, column=1, value="当前导出范围内暂无生效的净变更记录")
        empty_c.font = Font(name=_FONT_CN, size=10, color="64748B", italic=True)
        empty_c.alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[cur_row].height = 28
        cur_row += 1

    # 底部极简图例与使用说明
    cur_row += 1
    tips = [
        "图例说明：L1 改名（影响下游 SQL/视图/代码）  ·  L2 转类型（跨大类转换）  ·  L3 缩精度（存在截断风险）  ·  L4 安全变更（扩容或仅改注释）",
        "编辑指引：「有效变更清单」数据区零合并单元格，支持自由筛选、排序、增删行与人工协作填报；删改明细行后本页 KPI 将在 Excel/WPS 中自动重算。",
        "复放提示：人工审校微调「有效变更清单」后，可直接上传至 Data.O.G 贯标执行队列复放至 UAT/生产环境（系统自动跳过总览与审计辅助页签）。",
    ]
    tip_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    for line in tips:
        ws.merge_cells(start_row=cur_row, start_column=1, end_row=cur_row, end_column=11)
        tc = ws.cell(row=cur_row, column=1, value=line)
        tc.font = Font(name=_FONT_CN, size=9, color="475569")
        tc.fill = tip_fill
        tc.alignment = Alignment(horizontal="left", vertical="center", indent=1)
        ws.row_dimensions[cur_row].height = 20
        cur_row += 1

    # 设置列宽
    overview_widths = [8, 18, 16, 28, 22, 13, 9, 9, 9, 14, 20]
    for c_idx, w in enumerate(overview_widths, start=1):
        ws.column_dimensions[get_column_letter(c_idx)].width = w
    _configure_print_landscape(ws, title_rows="8:8")
    return cached_cells


def _write_effective_sheet(
    ws: Any,
    *,
    effective_rows: Sequence[Dict[str, Any]],
    include_collab_cols: bool,
) -> None:
    """填充 Sheet 2「有效变更清单」（核心人工编辑页，数据区零合并单元格）."""
    ws.sheet_properties.tabColor = "0071E3"

    base_headers = [
        "序号",
        "数据源",
        "模式名",
        "表名",
        "表中文名",
        "原字段名",
        "原字段类型",
        "原注释",
        "新字段名",
        "新字段类型",
        "新注释",
        "变更内容",
        "危险等级",
        "标准编码",
        "标准名称",
        "执行方式",
        "最近变更时间",
    ]
    collab_headers = ["影响系统/下游", "处理状态", "负责人", "人工备注"]
    headers = base_headers + (collab_headers if include_collab_cols else [])
    total_cols = len(headers)

    # Row 1: 分组彩带（仅表头合并）
    groups = [
        (1, 5, "库表定位", "334155", "F1F5F9", "1E293B"),
        (6, 8, "修改前", "475569", "F1F5F9", "334155"),
        (9, 11, "修改后", "1D4ED8", "EFF6FF", "1E3A8A"),
        (12, 17, "变更与标准", "3730A3", "EEF2FF", "312E81"),
    ]
    if include_collab_cols:
        groups.append((18, 21, "人工协作编辑区", "065F46", "ECFDF5", "065F46"))

    ws.row_dimensions[1].height = 24
    ws.row_dimensions[2].height = 28
    for sc, ec, g_title, g_bg, sub_bg, sub_fg in groups:
        ws.merge_cells(start_row=1, start_column=sc, end_row=1, end_column=ec)
        g_fill = PatternFill(start_color=g_bg, end_color=g_bg, fill_type="solid")
        sub_fill = PatternFill(start_color=sub_bg, end_color=sub_bg, fill_type="solid")
        for c_i in range(sc, ec + 1):
            c1 = ws.cell(row=1, column=c_i)
            c1.fill = g_fill
            c1.border = _make_border(
                left=_MED_COLLAB_LEFT if (include_collab_cols and c_i == 18) else _THIN_BORDER_SIDE
            )
        top_cell = ws.cell(row=1, column=sc, value=g_title)
        top_cell.font = Font(name=_FONT_CN, size=10, bold=True, color="FFFFFF")
        top_cell.alignment = Alignment(horizontal="center", vertical="center")

        for c_i in range(sc, ec + 1):
            c2 = ws.cell(row=2, column=c_i, value=headers[c_i - 1])
            c2.fill = sub_fill
            c2.font = Font(name=_FONT_CN, size=9.5, bold=True, color=sub_fg)
            c2.alignment = Alignment(
                horizontal="center" if c_i in (1, 12, 13, 16, 19) else "left",
                vertical="center",
                wrap_text=True,
            )
            c2.border = _make_border(
                bottom=_HEADER_BOTTOM_SIDE,
                left=_MED_COLLAB_LEFT if (include_collab_cols and c_i == 18) else _THIN_BORDER_SIDE,
            )

    # 样式复用对象
    fill_white = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
    fill_collab = PatternFill(start_color="FFFDF5", end_color="FFFDF5", fill_type="solid")
    fill_name_old = PatternFill(start_color="FFF1F2", end_color="FFF1F2", fill_type="solid")
    fill_name_new = PatternFill(start_color="FFE4E6", end_color="FFE4E6", fill_type="solid")
    fill_type_old = PatternFill(start_color="FFFBEB", end_color="FFFBEB", fill_type="solid")
    fill_type_new = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")
    fill_cmt_old = PatternFill(start_color="F0F9FF", end_color="F0F9FF", fill_type="solid")
    fill_cmt_new = PatternFill(start_color="E0F2FE", end_color="E0F2FE", fill_type="solid")

    font_cn = Font(name=_FONT_CN, size=10, color="0F172A")
    font_cn_muted = Font(name=_FONT_CN, size=10, color="64748B")
    font_mono = Font(name=_FONT_MONO, size=9.5, color="0F172A")
    font_mono_muted = Font(name=_FONT_MONO, size=9.5, color="64748B")
    font_name_old = Font(name=_FONT_MONO, size=9.5, color="9F1239")
    font_name_new = Font(name=_FONT_MONO, size=9.5, bold=True, color="9F1239")
    font_type_old = Font(name=_FONT_MONO, size=9.5, color="92400E")
    font_type_new = Font(name=_FONT_MONO, size=9.5, bold=True, color="92400E")
    font_cmt_old = Font(name=_FONT_CN, size=10, color="075985")
    font_cmt_new = Font(name=_FONT_CN, size=10, bold=True, color="075985")

    mono_cols = {1, 3, 4, 6, 7, 9, 10, 14}
    center_cols = {1, 12, 13, 16, 19}

    prev_table_key: Optional[Tuple[str, str, str]] = None
    cur_row = 3
    for idx, r in enumerate(effective_rows, start=1):
        t_key = (
            str(r.get("connection_id") or ""),
            str(r.get("schema_name") or "public").lower(),
            str(r.get("table_name") or "").lower(),
        )
        is_new_table_group = prev_table_key is not None and t_key != prev_table_key
        prev_table_key = t_key

        name_changed = bool(r.get("name_changed"))
        type_changed = bool(r.get("type_changed"))
        comment_changed = bool(r.get("comment_changed"))

        risk_lbl, r_bg, r_fg = _risk_display(r.get("risk_level") or "L4")
        change_cnt = int(r.get("change_count") or len(r.get("change_ids") or []) or 1)
        exec_way = (
            f"多次累计({change_cnt}次)"
            if change_cnt > 1
            else strategy_cn(str(r.get("strategy") or "DIRECT_ALTER"))
        )

        row_vals: List[Any] = [
            idx,
            sanitize_excel_cell(r.get("connection_name") or r.get("connection_id") or ""),
            sanitize_excel_cell(r.get("schema_name") or "public"),
            sanitize_excel_cell(r.get("table_name") or ""),
            sanitize_excel_cell(r.get("table_comment") or ""),
            sanitize_excel_cell(r.get("original_col_name") or ""),
            sanitize_excel_cell(r.get("original_col_type") or ""),
            sanitize_excel_cell(r.get("original_col_comment") or ""),
            sanitize_excel_cell(r.get("current_col_name") or ""),
            sanitize_excel_cell(r.get("current_col_type") or ""),
            sanitize_excel_cell(r.get("current_col_comment") or ""),
            sanitize_excel_cell(r.get("change_summary") or ""),
            risk_lbl,
            sanitize_excel_cell(r.get("std_code") or ""),
            sanitize_excel_cell(r.get("std_cn_name") or ""),
            exec_way,
            sanitize_excel_cell(r.get("latest_change_at") or ""),
        ]
        if include_collab_cols:
            row_vals.extend(
                [
                    "",
                    "待确认",
                    "",
                    sanitize_excel_cell(r.get("note") or ""),
                ]
            )

        top_side = _MED_GROUP_TOP if is_new_table_group else _THIN_BORDER_SIDE
        for c_idx, val in enumerate(row_vals, start=1):
            cell = ws.cell(row=cur_row, column=c_idx, value=val)
            left_side = _MED_COLLAB_LEFT if (include_collab_cols and c_idx == 18) else _THIN_BORDER_SIDE
            cell.border = _make_border(top=top_side, left=left_side)
            cell.alignment = Alignment(
                horizontal="center" if c_idx in center_cols else "left",
                vertical="center",
                wrap_text=c_idx in (5, 8, 11, 15, 18, 21),
            )

            # 默认底色与字体
            if include_collab_cols and c_idx >= 18:
                cell.fill = fill_collab
                cell.font = font_cn
            else:
                cell.fill = fill_white
                cell.font = font_mono if c_idx in mono_cols else font_cn

            # 单元格级差异高亮
            if c_idx == 6:
                if name_changed:
                    cell.fill = fill_name_old
                    cell.font = font_name_old
                else:
                    cell.font = font_mono_muted
            elif c_idx == 9:
                if name_changed:
                    cell.fill = fill_name_new
                    cell.font = font_name_new
                else:
                    cell.font = font_mono_muted
            elif c_idx == 7:
                if type_changed:
                    cell.fill = fill_type_old
                    cell.font = font_type_old
                else:
                    cell.font = font_mono_muted
            elif c_idx == 10:
                if type_changed:
                    cell.fill = fill_type_new
                    cell.font = font_type_new
                else:
                    cell.font = font_mono_muted
            elif c_idx == 8:
                if comment_changed:
                    cell.fill = fill_cmt_old
                    cell.font = font_cmt_old
                else:
                    cell.font = font_cn_muted
            elif c_idx == 11:
                if comment_changed:
                    cell.fill = fill_cmt_new
                    cell.font = font_cmt_new
                else:
                    cell.font = font_cn_muted
            elif c_idx == 13:
                cell.fill = PatternFill(start_color=r_bg, end_color=r_bg, fill_type="solid")
                cell.font = Font(name=_FONT_CN, size=9.5, bold=True, color=r_fg)

        cur_row += 1

    last_data_row = max(2, cur_row - 1)
    ws.freeze_panes = "F3"
    ws.auto_filter.ref = f"A2:{get_column_letter(total_cols)}{last_data_row}"

    col_bounds: List[Tuple[float, float]] = [
        (6, 9),    # 1 序号
        (12, 22),  # 2 数据源
        (10, 18),  # 3 模式名
        (16, 32),  # 4 表名
        (12, 24),  # 5 表中文名
        (14, 28),  # 6 原字段名
        (14, 24),  # 7 原字段类型
        (14, 28),  # 8 原注释
        (14, 28),  # 9 新字段名
        (14, 24),  # 10 新字段类型
        (14, 28),  # 11 新注释
        (12, 20),  # 12 变更内容
        (12, 16),  # 13 危险等级
        (12, 20),  # 14 标准编码
        (12, 24),  # 15 标准名称
        (12, 18),  # 16 执行方式
        (18, 22),  # 17 最近变更时间
    ]
    if include_collab_cols:
        col_bounds.extend(
            [
                (16, 26),  # 18 影响系统/下游
                (13, 16),  # 19 处理状态
                (11, 16),  # 20 负责人
                (20, 36),  # 21 人工备注
            ]
        )
    widths = _auto_fit_columns(ws, col_bounds, header_row=2)

    # 动态行高
    for r_idx in range(3, cur_row):
        pairs = [
            (ws.cell(row=r_idx, column=5).value, widths[4]),
            (ws.cell(row=r_idx, column=8).value, widths[7]),
            (ws.cell(row=r_idx, column=11).value, widths[10]),
            (ws.cell(row=r_idx, column=15).value, widths[14]),
        ]
        if include_collab_cols:
            pairs.append((ws.cell(row=r_idx, column=21).value, widths[20]))
        ws.row_dimensions[r_idx].height = _estimate_row_height(pairs, min_h=22.0, max_h=96.0)

    # 人工协作下拉与条件格式
    if include_collab_cols:
        dv_end = max(100, last_data_row + 50)
        dv_range = f"S3:S{dv_end}"
        dv = DataValidation(
            type="list",
            formula1='"待确认,待下游改造,已完成改造,无需处理"',
            allow_blank=True,
        )
        dv.promptTitle = "处理状态"
        dv.prompt = "请选择下游改造处理进度"
        ws.add_data_validation(dv)
        dv.add(dv_range)

        status_rules = [
            ('"待确认"', "F1F5F9", "475569"),
            ('"待下游改造"', "FEF3C7", "B45309"),
            ('"已完成改造"', "DCFCE7", "15803D"),
            ('"无需处理"', "E2E8F0", "64748B"),
        ]
        for formula_val, bg_hex, fg_hex in status_rules:
            ws.conditional_formatting.add(
                dv_range,
                CellIsRule(
                    operator="equal",
                    formula=[formula_val],
                    fill=PatternFill(start_color=bg_hex, end_color=bg_hex, fill_type="solid"),
                    font=Font(name=_FONT_CN, size=9.5, bold=True, color=fg_hex),
                ),
            )

    _configure_print_landscape(ws, title_rows="1:2")


def _write_audit_sheet(ws: Any, *, log_rows_desc: Sequence[Dict[str, Any]]) -> None:
    """填充 Sheet 3「变更日志台账」（全量不可变审计流水）."""
    ws.sheet_properties.tabColor = "64748B"
    headers = [
        "日志ID",
        "发生时间",
        "批次号",
        "事件类型",
        "状态",
        "数据源",
        "模式名",
        "表名",
        "表中文名",
        "原字段名",
        "原字段类型",
        "原注释",
        "新字段名",
        "新字段类型",
        "新注释",
        "标准编码",
        "标准名称",
        "危险等级",
        "风险说明",
        "执行策略",
        "备份表名",
        "回滚时间",
        "备注",
    ]
    th_fill = PatternFill(start_color="334155", end_color="334155", fill_type="solid")
    th_font = Font(name=_FONT_CN, size=10, bold=True, color="FFFFFF")
    ws.row_dimensions[1].height = 28
    for c_idx, h in enumerate(headers, start=1):
        c = ws.cell(row=1, column=c_idx, value=h)
        c.fill = th_fill
        c.font = th_font
        c.alignment = Alignment(
            horizontal="center" if c_idx in (1, 4, 5, 18, 20) else "left",
            vertical="center",
        )
        c.border = _make_border(bottom=_HEADER_BOTTOM_SIDE)

    font_cn = Font(name=_FONT_CN, size=10, color="0F172A")
    font_mono = Font(name=_FONT_MONO, size=9.5, color="0F172A")
    font_strike_cn = Font(name=_FONT_CN, size=10, color="94A3B8", strike=True)
    font_strike_mono = Font(name=_FONT_MONO, size=9.5, color="94A3B8", strike=True)
    fill_white = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
    fill_zebra = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    fill_rb_status = PatternFill(start_color="EFF6FF", end_color="EFF6FF", fill_type="solid")
    fill_ok_status = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
    mono_cols = {1, 3, 7, 8, 10, 11, 13, 14, 16, 21}

    cur_row = 2
    for idx, r in enumerate(log_rows_desc, start=1):
        is_rb_event = str(r.get("event_type") or "").upper() == "ROLLBACK"
        is_rolled_back = (not is_rb_event) and str(r.get("status") or "").upper() == "ROLLED_BACK"
        event_cn = "物理回滚" if is_rb_event else "落标改造"
        status_cn = "已执行回滚" if is_rb_event else ("已回滚" if is_rolled_back else "生效中")
        risk_lbl, r_bg, r_fg = (
            ("回滚审计", "EFF6FF", "1D4ED8")
            if is_rb_event
            else _risk_display(r.get("risk_level") or "L4")
        )

        vals = [
            int(r.get("id") or 0),
            sanitize_excel_cell(r.get("created_at") or ""),
            sanitize_excel_cell(r.get("batch_id") or ""),
            event_cn,
            status_cn,
            sanitize_excel_cell(r.get("connection_name") or r.get("connection_id") or ""),
            sanitize_excel_cell(r.get("schema_name") or "public"),
            sanitize_excel_cell(r.get("table_name") or ""),
            sanitize_excel_cell(r.get("table_comment") or ""),
            sanitize_excel_cell(r.get("before_col_name") or ""),
            sanitize_excel_cell(r.get("before_col_type") or ""),
            sanitize_excel_cell(r.get("before_col_comment") or ""),
            sanitize_excel_cell(r.get("after_col_name") or ""),
            sanitize_excel_cell(r.get("after_col_type") or ""),
            sanitize_excel_cell(r.get("after_col_comment") or ""),
            sanitize_excel_cell(r.get("std_code") or ""),
            sanitize_excel_cell(r.get("std_cn_name") or ""),
            risk_lbl,
            sanitize_excel_cell("；".join(r.get("risk_factors") or [])),
            strategy_cn(str(r.get("strategy") or "")),
            sanitize_excel_cell(r.get("backup_table_name") or ""),
            sanitize_excel_cell(r.get("rolled_back_at") or ""),
            sanitize_excel_cell(r.get("note") or ""),
        ]
        row_fill = fill_zebra if idx % 2 == 0 else fill_white
        for c_idx, v in enumerate(vals, start=1):
            cell = ws.cell(row=cur_row, column=c_idx, value=v)
            cell.fill = row_fill
            cell.border = _make_border()
            if is_rolled_back:
                cell.font = font_strike_mono if c_idx in mono_cols else font_strike_cn
            else:
                cell.font = font_mono if c_idx in mono_cols else font_cn
            cell.alignment = Alignment(
                horizontal="center" if c_idx in (1, 4, 5, 18, 20) else "left",
                vertical="center",
                wrap_text=c_idx in (12, 15, 19, 23),
            )
            if c_idx == 5 and not is_rolled_back:
                if is_rb_event:
                    cell.fill = fill_rb_status
                    cell.font = Font(name=_FONT_CN, size=9.5, bold=True, color="1D4ED8")
                else:
                    cell.fill = fill_ok_status
                    cell.font = Font(name=_FONT_CN, size=9.5, bold=True, color="15803D")
            elif c_idx == 18 and not is_rolled_back:
                cell.fill = PatternFill(start_color=r_bg, end_color=r_bg, fill_type="solid")
                cell.font = Font(name=_FONT_CN, size=9.5, bold=True, color=r_fg)
        cur_row += 1

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(1, cur_row - 1)}"
    col_bounds = [
        (8, 10), (18, 21), (12, 18), (10, 12), (11, 13),
        (12, 20), (10, 16), (14, 28), (12, 22),
        (13, 24), (13, 22), (12, 24),
        (13, 24), (13, 22), (12, 24),
        (12, 18), (12, 20), (12, 15), (16, 30),
        (12, 16), (14, 28), (18, 21), (16, 32),
    ]
    widths = _auto_fit_columns(ws, col_bounds, header_row=1)
    for r_idx in range(2, cur_row):
        pairs = [
            (ws.cell(row=r_idx, column=19).value, widths[18]),
            (ws.cell(row=r_idx, column=23).value, widths[22]),
        ]
        ws.row_dimensions[r_idx].height = _estimate_row_height(pairs, min_h=22.0, max_h=88.0)
    _configure_print_landscape(ws, title_rows="1:1")


def _write_ddl_sheet(ws: Any, *, log_rows_desc: Sequence[Dict[str, Any]]) -> None:
    """填充 Sheet 4「DDL与回滚脚本」（SQL 独立留档页）."""
    ws.sheet_properties.tabColor = "0F766E"
    headers = [
        "日志ID",
        "发生时间",
        "事件类型",
        "状态",
        "数据源",
        "模式名",
        "表名",
        "字段变更",
        "危险等级",
        "执行策略",
        "备份表名",
        "正向落标 SQL",
        "逆向回滚 SQL",
    ]
    th_fill = PatternFill(start_color="0F766E", end_color="0F766E", fill_type="solid")
    th_font = Font(name=_FONT_CN, size=10, bold=True, color="FFFFFF")
    ws.row_dimensions[1].height = 28
    for c_idx, h in enumerate(headers, start=1):
        c = ws.cell(row=1, column=c_idx, value=h)
        c.fill = th_fill
        c.font = th_font
        c.alignment = Alignment(
            horizontal="center" if c_idx in (1, 3, 4, 9, 10) else "left",
            vertical="center",
        )
        c.border = _make_border(bottom=_HEADER_BOTTOM_SIDE)

    font_cn = Font(name=_FONT_CN, size=9.5, color="0F172A")
    font_mono = Font(name=_FONT_MONO, size=9, color="0F172A")
    font_sql = Font(name=_FONT_MONO, size=9, color="1E293B")
    fill_sql = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")

    cur_row = 2
    for r in log_rows_desc:
        is_rb_event = str(r.get("event_type") or "").upper() == "ROLLBACK"
        is_rolled_back = (not is_rb_event) and str(r.get("status") or "").upper() == "ROLLED_BACK"
        event_cn = "物理回滚" if is_rb_event else "落标改造"
        status_cn = "已执行回滚" if is_rb_event else ("已回滚" if is_rolled_back else "生效中")
        b_col = str(r.get("before_col_name") or "")
        a_col = str(r.get("after_col_name") or "")
        col_diff = f"{b_col} → {a_col}" if b_col.lower() != a_col.lower() else (a_col or b_col)
        risk_lbl = "回滚审计" if is_rb_event else _risk_display(r.get("risk_level") or "L4")[0]
        fwd_sql = sanitize_excel_cell(r.get("forward_sql") or "")
        rb_sql = sanitize_excel_cell(r.get("rollback_sql") or "")

        vals = [
            int(r.get("id") or 0),
            sanitize_excel_cell(r.get("created_at") or ""),
            event_cn,
            status_cn,
            sanitize_excel_cell(r.get("connection_name") or r.get("connection_id") or ""),
            sanitize_excel_cell(r.get("schema_name") or "public"),
            sanitize_excel_cell(r.get("table_name") or ""),
            sanitize_excel_cell(col_diff),
            risk_lbl,
            strategy_cn(str(r.get("strategy") or "")),
            sanitize_excel_cell(r.get("backup_table_name") or ""),
            fwd_sql,
            rb_sql,
        ]
        for c_idx, v in enumerate(vals, start=1):
            cell = ws.cell(row=cur_row, column=c_idx, value=v)
            cell.border = _make_border()
            if c_idx in (12, 13):
                cell.font = font_sql
                cell.fill = fill_sql
                cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
            else:
                cell.font = font_mono if c_idx in (1, 6, 7, 8, 11) else font_cn
                cell.alignment = Alignment(
                    horizontal="center" if c_idx in (1, 3, 4, 9, 10) else "left",
                    vertical="top",
                )
        ws.row_dimensions[cur_row].height = _estimate_row_height(
            [(fwd_sql, 56.0), (rb_sql, 56.0)], min_h=24.0, line_h=14.0, max_h=220.0
        )
        cur_row += 1

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(1, cur_row - 1)}"
    col_bounds = [
        (8, 10), (18, 21), (10, 12), (11, 13), (12, 20),
        (10, 16), (14, 28), (16, 30), (12, 15), (12, 16), (14, 26),
        (56, 62), (56, 62),
    ]
    _auto_fit_columns(ws, col_bounds, header_row=1)
    _configure_print_landscape(ws, title_rows="1:1")


def _write_checkpoints_sheet(ws: Any, *, checkpoints_desc: Sequence[Dict[str, Any]]) -> None:
    """填充 Sheet 5「Checkpoint快照」."""
    ws.sheet_properties.tabColor = "7C3AED"
    headers = [
        "Checkpoint ID",
        "名称",
        "类型",
        "作用域",
        "锚点日志ID",
        "当前状态",
        "其后生效变更",
        "风险构成",
        "创建时间",
        "说明",
    ]
    th_fill = PatternFill(start_color="5B21B6", end_color="5B21B6", fill_type="solid")
    th_font = Font(name=_FONT_CN, size=10, bold=True, color="FFFFFF")
    ws.row_dimensions[1].height = 28
    for c_idx, h in enumerate(headers, start=1):
        c = ws.cell(row=1, column=c_idx, value=h)
        c.fill = th_fill
        c.font = th_font
        c.alignment = Alignment(
            horizontal="center" if c_idx in (1, 3, 5, 6, 7) else "left",
            vertical="center",
        )
        c.border = _make_border(bottom=_HEADER_BOTTOM_SIDE)

    font_cn = Font(name=_FONT_CN, size=10, color="0F172A")
    font_mono = Font(name=_FONT_MONO, size=9.5, color="334155")
    fill_ok = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
    fill_warn = PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid")

    cur_row = 2
    for cp in checkpoints_desc:
        since_cnt = int(cp.get("changes_since_count") or 0)
        rc = cp.get("risk_counts_since") or {}
        risk_parts = [f"{k}×{int(rc.get(k) or 0)}" for k in ("L1", "L2", "L3", "L4") if int(rc.get(k) or 0) > 0]
        risk_summary = " · ".join(risk_parts) if risk_parts else "-"
        scope_text = cp.get("connection_name") or cp.get("connection_id") or "全工作区（全部数据源）"
        state_text = "已是当前点" if since_cnt <= 0 else f"可回滚 ({since_cnt} 条)"

        vals = [
            int(cp.get("id") or 0),
            sanitize_excel_cell(cp.get("name") or ""),
            "执行前自动点" if cp.get("auto_created") else "手动还原点",
            sanitize_excel_cell(scope_text),
            int(cp.get("anchor_log_id") or 0),
            state_text,
            since_cnt,
            risk_summary,
            sanitize_excel_cell(cp.get("created_at") or ""),
            sanitize_excel_cell(cp.get("description") or ""),
        ]
        for c_idx, v in enumerate(vals, start=1):
            cell = ws.cell(row=cur_row, column=c_idx, value=v)
            cell.border = _make_border()
            cell.font = font_mono if c_idx in (1, 5, 7) else font_cn
            cell.alignment = Alignment(
                horizontal="center" if c_idx in (1, 3, 5, 6, 7) else "left",
                vertical="center",
                wrap_text=c_idx == 10,
            )
            if c_idx == 6:
                if since_cnt <= 0:
                    cell.fill = fill_ok
                    cell.font = Font(name=_FONT_CN, size=9.5, bold=True, color="15803D")
                else:
                    cell.fill = fill_warn
                    cell.font = Font(name=_FONT_CN, size=9.5, bold=True, color="B45309")
        ws.row_dimensions[cur_row].height = 24
        cur_row += 1

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(1, cur_row - 1)}"
    col_bounds = [
        (14, 16), (20, 34), (14, 16), (18, 28), (12, 14),
        (14, 18), (13, 16), (18, 28), (18, 22), (20, 40),
    ]
    _auto_fit_columns(ws, col_bounds, header_row=1)
    _configure_print_landscape(ws, title_rows="1:1")


def build_changelog_workbook_bytes(
    *,
    effective_rows: Sequence[Dict[str, Any]],
    log_rows_desc: Sequence[Dict[str, Any]],
    checkpoints_desc: Sequence[Dict[str, Any]],
    meta: Optional[Dict[str, Any]] = None,
    include_sheets: Optional[Iterable[str]] = None,
    include_collab_cols: bool = True,
) -> bytes:
    """构建美观、可编辑的 5-Sheet 落标变更日志工作簿字节流."""
    sheet_set = _normalize_sheet_set(include_sheets)
    wb = openpyxl.Workbook()
    wb.calculation.fullCalcOnLoad = True
    # 移除默认空表，按固定顺序创建所需页签
    default_ws = wb.active
    wb.remove(default_ws)

    table_summaries = _build_table_summary_rows(effective_rows)
    has_effective = "effective" in sheet_set
    cached_overview_cells: Dict[str, Any] = {}
    overview_sheet_xml_path = ""

    if "overview" in sheet_set:
        ws_ov = wb.create_sheet(title=sanitize_excel_sheet_title(SHEET_TITLE_OVERVIEW, fallback="变更总览"))
        cached_overview_cells = _write_overview_sheet(
            ws_ov,
            effective_rows=effective_rows,
            table_summaries=table_summaries,
            meta=meta or {},
            has_effective_sheet=has_effective,
        )
        overview_sheet_xml_path = "xl/worksheets/sheet1.xml"

    if "effective" in sheet_set:
        ws_eff = wb.create_sheet(
            title=sanitize_excel_sheet_title(SHEET_TITLE_EFFECTIVE, fallback="有效变更清单")
        )
        _write_effective_sheet(
            ws_eff,
            effective_rows=effective_rows,
            include_collab_cols=bool(include_collab_cols),
        )

    if "audit" in sheet_set:
        ws_aud = wb.create_sheet(
            title=sanitize_excel_sheet_title(SHEET_TITLE_AUDIT, fallback="变更日志台账")
        )
        _write_audit_sheet(ws_aud, log_rows_desc=log_rows_desc)

    if "ddl" in sheet_set:
        ws_ddl = wb.create_sheet(
            title=sanitize_excel_sheet_title(SHEET_TITLE_DDL, fallback="DDL与回滚脚本")
        )
        _write_ddl_sheet(ws_ddl, log_rows_desc=log_rows_desc)

    if "checkpoints" in sheet_set:
        ws_cp = wb.create_sheet(
            title=sanitize_excel_sheet_title(SHEET_TITLE_CHECKPOINTS, fallback="Checkpoint快照")
        )
        _write_checkpoints_sheet(ws_cp, checkpoints_desc=checkpoints_desc)

    # 默认激活首页（若包含「变更总览」则停在「变更总览」，否则第一个页签）
    wb.active = 0

    out = io.BytesIO()
    wb.save(out)
    raw = out.getvalue()
    if cached_overview_cells and overview_sheet_xml_path:
        raw = _patch_formula_cached_values(
            raw,
            cached_overview_cells,
            sheet_xml_path=overview_sheet_xml_path,
        )
    return raw
