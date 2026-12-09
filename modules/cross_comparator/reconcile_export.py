"""Data.O.G v5.0.0 全量数据核对回执导出器（多 Sheet Excel + 独立离线 Apple HIG 交互网页）."""

from __future__ import annotations

import html
import io
import json
from typing import Any, Dict, List

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from core.platform.excel_io import sanitize_excel_row


_STATUS_CN = {
    "matched": "全量一致",
    "diff": "存在差异",
    "failed": "执行失败",
    "cancelled": "已停止",
    "running": "核对中",
    "pending": "等待中",
}

_KIND_CN = {
    "value_diff": "字段值差异",
    "only_in_source": "仅来源库存在",
    "only_in_target": "仅目标库存在",
    "dup_key_source": "来源库主键重复",
    "dup_key_target": "目标库主键重复",
}


def build_reconcile_receipt_xlsx_bytes(run: Dict[str, Any]) -> bytes:
    """将一次数据核对回执导出为多 Sheet Excel (.xlsx)：回执总览 / 表级结果 / 列级指纹 / 差异明细 / SQL存证."""
    wb = openpyxl.Workbook()
    hdr_fill = PatternFill(start_color="0F172A", end_color="0F172A", fill_type="solid")
    hdr_font = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")

    def _style_header(ws, ncols: int, widths: List[int]) -> None:
        for i in range(1, ncols + 1):
            cell = ws.cell(row=1, column=i)
            cell.fill = hdr_fill
            cell.font = hdr_font
            cell.alignment = Alignment(horizontal="center", vertical="center")
            ws.column_dimensions[get_column_letter(i)].width = widths[i - 1] if i - 1 < len(widths) else 20
        ws.freeze_panes = "A2"

    # Sheet 1: 回执总览
    ws1 = wb.active
    ws1.title = "回执总览"
    ws1.append(["核对指标", "结果值"])
    summary = run.get("summary") or {}
    for row in (
        ["批次号", run.get("batch_code", "")],
        ["比对链路", run.get("link_name", "")],
        ["核对状态", _STATUS_CN.get(str(run.get("status") or ""), str(run.get("status") or ""))],
        ["执行引擎", run.get("engine_mode", "auto")],
        ["过滤条件", run.get("filter_sql") or "（无过滤，全表核对）"],
        ["核对表数", f"{run.get('completed_tables', 0)} / {run.get('total_tables', 0)}"],
        ["一致表数 / 差异表数 / 失败表数", f"{run.get('passed_tables', 0)} / {run.get('diff_tables', 0)} / {run.get('failed_tables', 0)}"],
        ["来源总行数 / 目标总行数", f"{run.get('total_rows_source', 0)} / {run.get('total_rows_target', 0)}"],
        ["全量一致率", f"{summary.get('match_rate_pct', 0)}%"],
        ["差异总行数", run.get("total_diff_rows", 0)],
        ["白名单豁免单元格数", run.get("total_exempt_cells", 0)],
        ["总耗时 (ms)", run.get("elapsed_ms", 0)],
        ["创建时间", run.get("created_at", "")],
        ["完成时间", run.get("finished_at", "")],
        ["SHA-256 完整性存证", run.get("sha256_digest", "")],
    ):
        ws1.append(sanitize_excel_row(row))
    _style_header(ws1, 2, [28, 66])

    # Sheet 2: 表级汇总
    ws2 = wb.create_sheet("表级汇总")
    ws2.append([
        "来源表", "目标表", "状态", "引擎", "对齐键",
        "来源行数", "目标行数", "完全一致行", "仅源存在", "仅目存在",
        "值差异行", "白名单豁免", "耗时(ms)", "异常信息",
    ])
    items = run.get("items") or []
    for it in items:
        ws2.append(
            sanitize_excel_row([
                it.get("source_ref", ""),
                it.get("target_ref", ""),
                _STATUS_CN.get(str(it.get("status") or ""), str(it.get("status") or "")),
                it.get("engine_used", ""),
                ", ".join(it.get("key_columns") or []),
                it.get("row_count_source", 0),
                it.get("row_count_target", 0),
                it.get("matched_rows", 0),
                it.get("only_in_source_count", 0),
                it.get("only_in_target_count", 0),
                it.get("value_diff_rows", 0),
                it.get("exempt_cell_count", 0),
                it.get("elapsed_ms", 0),
                it.get("error_message", ""),
            ])
        )
    _style_header(ws2, 14, [26, 26, 12, 22, 20, 12, 12, 12, 12, 12, 12, 12, 12, 36])

    # Sheet 3: 列级指纹
    ws3 = wb.create_sheet("列级指纹")
    ws3.append([
        "表对", "来源字段", "目标字段", "源非空数", "目非空数",
        "源SUM", "目SUM", "源MIN", "目MIN", "源MAX", "目MAX",
        "逐行差异数", "白名单豁免数",
    ])
    for it in items:
        pair_lbl = f"{it.get('source_ref', '')} → {it.get('target_ref', '')}"
        for cs in it.get("col_stats") or []:
            ws3.append(
                sanitize_excel_row([
                    pair_lbl,
                    cs.get("source_col", ""),
                    cs.get("target_col", ""),
                    cs.get("source_non_null", ""),
                    cs.get("target_non_null", ""),
                    cs.get("source_sum", ""),
                    cs.get("target_sum", ""),
                    cs.get("source_min", ""),
                    cs.get("target_min", ""),
                    cs.get("source_max", ""),
                    cs.get("target_max", ""),
                    cs.get("diff_count", 0),
                    cs.get("exempt_count", 0),
                ])
            )
    _style_header(ws3, 13, [34, 20, 20, 12, 12, 18, 18, 18, 18, 18, 18, 12, 14])

    # Sheet 4: 差异明细
    ws4 = wb.create_sheet("差异明细")
    ws4.append(["表对", "差异类型", "对齐键值", "差异字段(源→目)", "来源库原值", "目标库原值"])
    for it in items:
        pair_lbl = f"{it.get('source_ref', '')} → {it.get('target_ref', '')}"
        for sm in it.get("diff_samples") or []:
            kind_lbl = _KIND_CN.get(str(sm.get("kind") or ""), str(sm.get("kind") or ""))
            key_str = json.dumps(sm.get("key") or {}, ensure_ascii=False)
            diffs = sm.get("diffs") or []
            if diffs:
                for d in diffs:
                    ws4.append(
                        sanitize_excel_row([
                            pair_lbl,
                            kind_lbl,
                            key_str,
                            f"{d.get('source_col', '')} → {d.get('target_col', '')}",
                            "NULL" if d.get("source_val") is None else str(d.get("source_val")),
                            "NULL" if d.get("target_val") is None else str(d.get("target_val")),
                        ])
                    )
            else:
                src_r = json.dumps(sm.get("source_row"), ensure_ascii=False) if sm.get("source_row") else ""
                tgt_r = json.dumps(sm.get("target_row"), ensure_ascii=False) if sm.get("target_row") else ""
                ws4.append(sanitize_excel_row([pair_lbl, kind_lbl, key_str, "整行缺失/多出", src_r, tgt_r]))
    _style_header(ws4, 6, [34, 16, 30, 28, 34, 34])

    # Sheet 5: SQL 存证
    ws5 = wb.create_sheet("SQL存证")
    ws5.append(["表对", "存证项", "只读 SQL 语句"])
    for it in items:
        pair_lbl = f"{it.get('source_ref', '')} → {it.get('target_ref', '')}"
        ev = it.get("sql_evidence") or {}
        for k, v in ev.items():
            if isinstance(v, str) and v.strip():
                ws5.append(sanitize_excel_row([pair_lbl, k, v]))
    _style_header(ws5, 3, [34, 24, 90])

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_reconcile_receipt_html_bytes(run: Dict[str, Any]) -> bytes:
    """构建零外链、Apple Pay 回执风格的独立离线 HTML 数据核对报告."""
    e = html.escape
    status = str(run.get("status") or "matched")
    status_lbl = _STATUS_CN.get(status, status)
    tone = "#198730" if status == "matched" else ("#b25e00" if status == "diff" else "#c92a22")
    bg_tone = "rgba(40,205,65,0.12)" if status == "matched" else ("rgba(255,159,10,0.14)" if status == "diff" else "rgba(255,59,48,0.12)")
    glyph = "✓" if status == "matched" else ("!" if status == "diff" else "×")
    summary = run.get("summary") or {}
    match_rate = summary.get("match_rate_pct", 100.0 if status == "matched" else 0.0)
    items = run.get("items") or []

    rows_html: List[str] = []
    for it in items:
        st = str(it.get("status") or "")
        st_lbl = _STATUS_CN.get(st, st)
        badge_cls = "ok" if st == "matched" else ("warn" if st == "diff" else "err")
        diff_blocks: List[str] = []
        for sm in (it.get("diff_samples") or [])[:100]:
            k_lbl = _KIND_CN.get(str(sm.get("kind") or ""), str(sm.get("kind") or ""))
            key_txt = json.dumps(sm.get("key") or {}, ensure_ascii=False)
            if sm.get("diffs"):
                for d in sm["diffs"]:
                    sv = "NULL" if d.get("source_val") is None else str(d.get("source_val"))
                    tv = "NULL" if d.get("target_val") is None else str(d.get("target_val"))
                    diff_blocks.append(
                        f"<tr><td>{e(k_lbl)}</td><td class='mono'>{e(key_txt)}</td>"
                        f"<td class='mono'>{e(str(d.get('source_col','')))} → {e(str(d.get('target_col','')))}</td>"
                        f"<td class='mono val-a'>{e(sv)}</td><td class='mono val-b'>{e(tv)}</td></tr>"
                    )
            else:
                sr = json.dumps(sm.get("source_row"), ensure_ascii=False) if sm.get("source_row") else "—"
                tr = json.dumps(sm.get("target_row"), ensure_ascii=False) if sm.get("target_row") else "—"
                diff_blocks.append(
                    f"<tr><td>{e(k_lbl)}</td><td class='mono'>{e(key_txt)}</td>"
                    f"<td>整行差异</td><td class='mono val-a'>{e(sr[:180])}</td><td class='mono val-b'>{e(tr[:180])}</td></tr>"
                )
        details_html = ""
        if diff_blocks:
            details_html = (
                "<details><summary>展开差异明细样本（最多展示前 100 条）</summary>"
                "<div class='tbl-wrap'><table><thead><tr><th>类型</th><th>对齐键</th><th>字段</th><th>来源库原值</th><th>目标库原值</th></tr></thead>"
                f"<tbody>{''.join(diff_blocks)}</tbody></table></div></details>"
            )
        rows_html.append(
            "<div class='item'>"
            f"<div class='item-head'><div><div class='mono strong'>{e(str(it.get('source_ref','')))} → {e(str(it.get('target_ref','')))}</div>"
            f"<div class='sub'>源 {int(it.get('row_count_source') or 0):,} 行 · 目 {int(it.get('row_count_target') or 0):,} 行 · "
            f"缺 {int(it.get('only_in_source_count') or 0):,} · 多 {int(it.get('only_in_target_count') or 0):,} · "
            f"值差 {int(it.get('value_diff_rows') or 0):,} · 豁免 {int(it.get('exempt_cell_count') or 0):,} · "
            f"{round(float(it.get('elapsed_ms') or 0)/1000.0, 2)}s</div></div>"
            f"<span class='pill {badge_cls}'>{e(st_lbl)}</span></div>"
            + (f"<div class='err-box'>{e(str(it.get('error_message') or ''))}</div>" if it.get("error_message") else "")
            + details_html
            + "</div>"
        )

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Data.O.G 数据核对回执 · {e(str(run.get('batch_code') or ''))}</title>
<style>
  :root {{ --bg:#f5f5f7; --card:#fff; --text:#1d1d1f; --sec:#6e6e73; --border:rgba(0,0,0,.09); --accent:#0071e3; }}
  @media (prefers-color-scheme: dark) {{
    :root {{ --bg:#141417; --card:#1f1f24; --text:#f5f5f7; --sec:#a1a1a6; --border:rgba(255,255,255,.1); --accent:#0a84ff; }}
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:32px 18px; background:var(--bg); color:var(--text); font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC",sans-serif; }}
  .wrap {{ max-width:920px; margin:0 auto; background:var(--card); border:1px solid var(--border); border-radius:18px; padding:28px 30px; box-shadow:0 18px 50px rgba(0,0,0,.08); }}
  .hero {{ text-align:center; padding-bottom:18px; border-bottom:1px solid var(--border); }}
  .glyph {{ width:48px; height:48px; border-radius:50%; background:{bg_tone}; color:{tone}; display:inline-flex; align-items:center; justify-content:center; font-size:22px; font-weight:700; }}
  h1 {{ margin:12px 0 4px; font-size:20px; }}
  .meta {{ font-size:12.5px; color:var(--sec); font-variant-numeric:tabular-nums; }}
  .kpis {{ display:grid; grid-template-columns:repeat(4,1fr); gap:12px; margin:20px 0; }}
  .kpi {{ background:var(--bg); border-radius:12px; padding:14px; text-align:center; }}
  .kpi-v {{ font-size:22px; font-weight:700; font-variant-numeric:tabular-nums; }}
  .kpi-l {{ font-size:11.5px; color:var(--sec); margin-top:4px; }}
  .item {{ padding:14px 0; border-bottom:1px solid var(--border); }}
  .item:last-child {{ border-bottom:0; }}
  .item-head {{ display:flex; justify-content:space-between; align-items:center; gap:12px; }}
  .strong {{ font-weight:600; font-size:13.5px; }}
  .sub {{ font-size:12px; color:var(--sec); margin-top:3px; font-variant-numeric:tabular-nums; }}
  .mono {{ font-family:"SF Mono",ui-monospace,Menlo,Consolas,monospace; }}
  .pill {{ padding:3px 10px; border-radius:999px; font-size:11.5px; font-weight:600; flex-shrink:0; }}
  .pill.ok {{ background:rgba(40,205,65,.14); color:#198730; }}
  .pill.warn {{ background:rgba(255,159,10,.16); color:#b25e00; }}
  .pill.err {{ background:rgba(255,59,48,.14); color:#c92a22; }}
  .err-box {{ margin-top:8px; padding:8px 12px; border-radius:8px; background:rgba(255,59,48,.1); color:#c92a22; font-size:12px; }}
  details {{ margin-top:10px; }}
  summary {{ cursor:pointer; font-size:12px; color:var(--accent); font-weight:600; }}
  .tbl-wrap {{ overflow:auto; margin-top:8px; border:1px solid var(--border); border-radius:10px; }}
  table {{ width:100%; border-collapse:collapse; font-size:12px; }}
  th, td {{ padding:7px 10px; text-align:left; border-bottom:1px solid var(--border); vertical-align:top; }}
  th {{ background:var(--bg); font-weight:600; color:var(--sec); }}
  .val-a {{ color:#b25e00; }}
  .val-b {{ color:#0071e3; }}
  .foot {{ margin-top:20px; padding-top:14px; border-top:1px solid var(--border); font-size:11px; color:var(--sec); display:flex; justify-content:space-between; gap:12px; flex-wrap:wrap; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="hero">
    <div class="glyph">{glyph}</div>
    <h1>{e(status_lbl)} · {e(str(run.get('link_name') or '数据比对'))}</h1>
    <div class="meta">批次 {e(str(run.get('batch_code') or ''))} · 引擎 {e(str(run.get('engine_mode') or 'auto'))} · 耗时 {round(float(run.get('elapsed_ms') or 0)/1000.0, 2)}s · {e(str(run.get('finished_at') or run.get('created_at') or ''))}</div>
  </div>
  <div class="kpis">
    <div class="kpi"><div class="kpi-v">{int(run.get('completed_tables') or 0)}/{int(run.get('total_tables') or 0)}</div><div class="kpi-l">核对表数</div></div>
    <div class="kpi"><div class="kpi-v" style="color:{tone}">{match_rate}%</div><div class="kpi-l">全量一致率</div></div>
    <div class="kpi"><div class="kpi-v">{int(run.get('total_diff_rows') or 0):,}</div><div class="kpi-l">差异总行数</div></div>
    <div class="kpi"><div class="kpi-v" style="color:var(--accent)">{int(run.get('total_exempt_cells') or 0):,}</div><div class="kpi-l">白名单豁免</div></div>
  </div>
  <div>{''.join(rows_html)}</div>
  <div class="foot">
    <span>Data.O.G v5.0.0 全量数据核对回执</span>
    <span class="mono">SHA-256: {e(str(run.get('sha256_digest') or ''))}</span>
  </div>
</div>
</body>
</html>"""
    return doc.encode("utf-8")
