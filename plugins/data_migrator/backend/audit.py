"""不可篡改 SHA-256 审计回执账本 (audit.py)."""

from __future__ import annotations

import datetime
import hashlib
import html
import json
import uuid
from typing import Any, Dict, List, Optional

from .diagnostics import (
    collect_unified_error_details,
    format_diagnostic_report_text,
    stage_label,
)


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def compute_receipt_digest(payload: Dict[str, Any]) -> str:
    """对规范化回执载荷计算 SHA-256 完整性摘要."""
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def record_receipt(
    store: Any,
    *,
    action_type: str,
    status: str,
    job_id: str = "",
    env_tier: str = "",
    engine_used: str = "",
    source_label: str = "",
    target_label: str = "",
    elapsed_ms: int = 0,
    summary: Optional[Dict[str, Any]] = None,
    reconcile: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """写入一条带 SHA-256 防篡改摘要的本地私有审计回执."""
    receipt_id = f"RCP-{datetime.datetime.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6].upper()}"
    created_at = _now_str()
    summary_obj = dict(summary or {})
    reconcile_obj = dict(reconcile or {})
    digest_payload = {
        "receipt_id": receipt_id,
        "job_id": job_id,
        "action_type": action_type,
        "env_tier": env_tier,
        "engine_used": engine_used,
        "source_label": source_label,
        "target_label": target_label,
        "status": status,
        "elapsed_ms": int(elapsed_ms or 0),
        "summary": summary_obj,
        "created_at": created_at,
    }
    sha256_digest = compute_receipt_digest(digest_payload)

    with store.module_db(scope="private") as conn:
        conn.execute(
            """
            INSERT INTO plg_data_migrator_audit_receipts (
                receipt_id, job_id, action_type, env_tier, engine_used,
                source_label, target_label, status, elapsed_ms,
                summary_json, reconcile_json, sha256_digest, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                receipt_id,
                job_id,
                action_type,
                env_tier,
                engine_used,
                source_label,
                target_label,
                status,
                int(elapsed_ms or 0),
                json.dumps(summary_obj, ensure_ascii=False),
                json.dumps(reconcile_obj, ensure_ascii=False),
                sha256_digest,
                created_at,
            ),
        )

    return {
        "receipt_id": receipt_id,
        "job_id": job_id,
        "action_type": action_type,
        "env_tier": env_tier,
        "engine_used": engine_used,
        "source_label": source_label,
        "target_label": target_label,
        "status": status,
        "elapsed_ms": int(elapsed_ms or 0),
        "summary": summary_obj,
        "reconcile": reconcile_obj,
        "sha256_digest": sha256_digest,
        "digest_valid": True,
        "created_at": created_at,
    }


def _row_to_receipt(row: Any) -> Dict[str, Any]:
    d = dict(row)
    try:
        summary = json.loads(d.get("summary_json") or "{}")
    except Exception:
        summary = {}
    try:
        reconcile = json.loads(d.get("reconcile_json") or "{}")
    except Exception:
        reconcile = {}

    expected = compute_receipt_digest(
        {
            "receipt_id": d["receipt_id"],
            "job_id": d.get("job_id") or "",
            "action_type": d.get("action_type") or "",
            "env_tier": d.get("env_tier") or "",
            "engine_used": d.get("engine_used") or "",
            "source_label": d.get("source_label") or "",
            "target_label": d.get("target_label") or "",
            "status": d.get("status") or "",
            "elapsed_ms": int(d.get("elapsed_ms") or 0),
            "summary": summary,
            "created_at": d.get("created_at") or "",
        }
    )
    return {
        "receipt_id": d["receipt_id"],
        "job_id": d.get("job_id") or "",
        "action_type": d.get("action_type") or "",
        "env_tier": d.get("env_tier") or "",
        "engine_used": d.get("engine_used") or "",
        "source_label": d.get("source_label") or "",
        "target_label": d.get("target_label") or "",
        "status": d.get("status") or "",
        "elapsed_ms": int(d.get("elapsed_ms") or 0),
        "summary": summary,
        "reconcile": reconcile,
        "sha256_digest": d.get("sha256_digest") or "",
        "digest_valid": expected == (d.get("sha256_digest") or ""),
        "created_at": d.get("created_at") or "",
    }


def list_receipts(store: Any, limit: int = 80, action_type: str = "") -> List[Dict[str, Any]]:
    safe_limit = max(1, min(300, int(limit or 80)))
    with store.module_db(scope="private") as conn:
        if action_type:
            rows = conn.execute(
                """
                SELECT * FROM plg_data_migrator_audit_receipts
                WHERE action_type = ?
                ORDER BY created_at DESC LIMIT ?
                """,
                (action_type.strip(), safe_limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT * FROM plg_data_migrator_audit_receipts
                ORDER BY created_at DESC LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
    return [_row_to_receipt(r) for r in rows]


def get_receipt(store: Any, receipt_id: str) -> Optional[Dict[str, Any]]:
    with store.module_db(scope="private") as conn:
        row = conn.execute(
            "SELECT * FROM plg_data_migrator_audit_receipts WHERE receipt_id = ? OR job_id = ? ORDER BY created_at DESC LIMIT 1",
            (receipt_id, receipt_id),
        ).fetchone()
    return _row_to_receipt(row) if row else None


def attach_reconcile_to_receipt(store: Any, job_id: str, reconcile_result: Dict[str, Any]) -> None:
    """将轧差核对结果附加到最新关联回执（不改原始任务 summary 摘要以保留原始防篡改链）."""
    with store.module_db(scope="private") as conn:
        conn.execute(
            """
            UPDATE plg_data_migrator_audit_receipts
            SET reconcile_json = ?
            WHERE job_id = ? AND action_type IN ('migration', 'csv_import', 'csv_export', 'archive_restore', 'archive_export')
            """,
            (json.dumps(reconcile_result, ensure_ascii=False), job_id),
        )


def render_receipt_log(receipt: Dict[str, Any], fmt: str = "log", *, scope: str = "all") -> str:
    """生成可供查看与离线归档的详细 `.log` 文本或 `.md` Markdown 诊断摘要."""
    return format_diagnostic_report_text(receipt, format_kind=fmt, scope=scope)


def render_receipt_html(receipt: Dict[str, Any], *, scope: str = "all") -> str:
    """生成独立可归档打印的 Apple Pay 风格离线验收与失败诊断 HTML 凭证."""
    esc = html.escape
    only_slow_err = str(scope or "all").strip().lower() in ("slow_errors", "slow_and_errors", "issues")
    summary = receipt.get("summary") or {}
    reconcile = receipt.get("reconcile") or {}
    job_meta = summary.get("job_meta") if isinstance(summary.get("job_meta"), dict) else {}
    tables = summary.get("tables") or receipt.get("table_states") or []
    failed_shards = summary.get("failed_shards_detail") or []
    fallback_reasons = summary.get("fallback_reasons") or []
    sidecar_stderr = summary.get("sidecar_stderr") or []
    logs = summary.get("logs") or []
    err_details = collect_unified_error_details(summary, fallback_error_msg=str(receipt.get("error_msg") or ""))

    diag_trace = receipt.get("diagnostic_trace") if isinstance(receipt.get("diagnostic_trace"), dict) else None
    diag_summary = summary.get("diagnostic_summary") if isinstance(summary.get("diagnostic_summary"), dict) else None
    diag_data = diag_trace if (diag_trace and diag_trace.get("enabled")) else (
        diag_summary if (diag_summary and diag_summary.get("enabled")) else None
    )

    rows_html: List[str] = []
    for t in tables:
        st_str = str(t.get("status") or "")
        st_cls = "st-ok" if st_str == "done" else ("st-err" if st_str == "failed" else "st-warn")
        extra_bits: List[str] = []
        if t.get("fallback_reason"):
            extra_bits.append(f"<div class='sub warn'>Rust 降级：{esc(str(t['fallback_reason']))}</div>")
        t_errs = t.get("errors") or []
        if t_errs:
            extra_bits.append(f"<div class='sub err'>异常：{esc(str(t_errs[0]))}" + (f"（共 {len(t_errs)} 项）" if len(t_errs) > 1 else "") + "</div>")
        proofs = t.get("sql_proofs") or []
        if proofs:
            proof_txt = "\n\n".join(str(p) for p in proofs[:20])
            extra_bits.append(
                f"<details class='sql-det'><summary>SQL 存证 ({len(proofs)} 条)</summary><pre>{esc(proof_txt)}</pre></details>"
            )
        tgt_suffix = f" → {t.get('tgt_key')}" if t.get("tgt_key") else ""
        rows_html.append(
            f"<tr><td><code>{esc(str(t.get('table_key') or '') + tgt_suffix)}</code>{''.join(extra_bits)}</td>"
            f"<td class='num'>{int(t.get('rows_done') or 0):,}</td>"
            f"<td><span class='pill {st_cls}'>{esc(st_str)}</span></td>"
            f"<td>{esc(str(t.get('highway') or ''))}</td></tr>"
        )

    err_cards_html: List[str] = []
    for idx, ed in enumerate(err_details, start=1):
        badges = [f"<span class='pill st-err'>{esc(str(ed.get('category') or '执行异常'))}</span>"]
        badges.append(f"<span class='pill st-muted'>{esc(str(ed.get('stage_label') or stage_label(ed.get('stage') or '')))}</span>")
        if ed.get("sqlstate"):
            badges.append(f"<span class='pill st-warn'><code>{esc(str(ed['sqlstate']))}</code></span>")
        if ed.get("error_type"):
            badges.append(f"<span class='pill st-muted'><code>{esc(str(ed['error_type']))}</code></span>")
        scope_parts = []
        if ed.get("table_key"):
            scope_parts.append(str(ed["table_key"]) + (f" → {ed['tgt_key']}" if ed.get("tgt_key") else ""))
        if ed.get("shard_label"):
            scope_parts.append(f"分片 {ed['shard_label']}")
        if ed.get("partition_name"):
            scope_parts.append(f"分区 {ed['partition_name']}")
        if ed.get("ts"):
            scope_parts.append(str(ed["ts"]))
        extra_blocks: List[str] = []
        if ed.get("predicate_sql"):
            extra_blocks.append(f"<div class='kv'><b>分片条件：</b><code>{esc(str(ed['predicate_sql']))}</code></div>")
        if ed.get("db_detail"):
            extra_blocks.append(f"<div class='kv'><b>数据库诊断：</b>{esc(str(ed['db_detail']))}</div>")
        if ed.get("cause"):
            extra_blocks.append(f"<div class='kv'><b>底层原因：</b>{esc(str(ed['cause']))}</div>")
        if ed.get("hint"):
            extra_blocks.append(f"<div class='hint'><b>排查建议：</b>{esc(str(ed['hint']))}</div>")
        if ed.get("sql"):
            extra_blocks.append(f"<details class='sql-det' open><summary>关联失败 SQL</summary><pre>{esc(str(ed['sql']))}</pre></details>")
        if ed.get("traceback_tail"):
            extra_blocks.append(f"<details class='sql-det'><summary>调用栈尾部</summary><pre>{esc(str(ed['traceback_tail']))}</pre></details>")
        scope_html = (
            f"<div class='err-scope'>{esc(' · '.join(scope_parts))}</div>"
            if scope_parts
            else ""
        )
        err_cards_html.append(
            f"<div class='err-card'>"
            f"<div class='err-hd'><b>#{idx}</b> {''.join(badges)}</div>"
            f"{scope_html}"
            f"<pre class='err-msg'>{esc(str(ed.get('message') or ''))}</pre>"
            f"{''.join(extra_blocks)}"
            f"</div>"
        )

    shard_rows_html: List[str] = []
    for sh in failed_shards:
        s_lbl = sh.get("shard_label") or sh.get("label") or f"#{sh.get('shard_idx', '')}"
        cond = " · ".join(x for x in (sh.get("partition_name") or "", sh.get("predicate_sql") or "") if x)
        shard_rows_html.append(
            f"<tr><td><code>{esc(str(sh.get('table_key') or '-'))}</code></td>"
            f"<td>{esc(str(s_lbl))}</td>"
            f"<td><code>{esc(cond or '-')}</code></td>"
            f"<td class='num'>{int(sh.get('rows_done') or 0):,} / {int(sh.get('elapsed_ms') or 0)} ms</td>"
            f"<td class='err'>{esc(str(sh.get('error_msg') or ''))}</td></tr>"
        )

    log_rows_html: List[str] = []
    for entry in logs:
        if not isinstance(entry, dict):
            continue
        lv = str(entry.get("level") or "INFO").upper()
        if only_slow_err and lv not in ("ERROR", "WARN"):
            continue
        lv_cls = "st-err" if lv == "ERROR" else ("st-warn" if lv == "WARN" else "st-muted")
        scope = " / ".join(x for x in (str(entry.get("table_key") or ""), str(entry.get("shard_label") or "")) if x)
        msg_html = esc(str(entry.get("message") or ""))
        if entry.get("detail"):
            msg_html += f"<div class='sub'>{esc(str(entry['detail']))}</div>"
        if entry.get("hint"):
            msg_html += f"<div class='sub warn'>建议：{esc(str(entry['hint']))}</div>"
        if entry.get("sql"):
            msg_html += f"<details class='sql-det'><summary>SQL</summary><pre>{esc(str(entry['sql']))}</pre></details>"
        log_rows_html.append(
            f"<tr><td class='num nowrap'>{esc(str(entry.get('ts') or ''))}</td>"
            f"<td><span class='pill {lv_cls}'>{esc(lv)}</span></td>"
            f"<td class='nowrap'>{esc(str(entry.get('stage_label') or stage_label(entry.get('stage') or '')))}</td>"
            f"<td><code>{esc(scope or '-')}</code></td>"
            f"<td>{msg_html}</td></tr>"
        )

    rec_rows = []
    for rt in reconcile.get("tables") or []:
        rec_rows.append(
            f"<tr><td><code>{esc(str(rt.get('table_key') or ''))}</code></td>"
            f"<td>{rt.get('source_rows', '-')}</td><td>{rt.get('target_rows', '-')}</td>"
            f"<td>{rt.get('row_diff', '-')}</td><td>{'一致' if rt.get('matched') else '存在差异'}</td></tr>"
        )

    is_csv_export = str(receipt.get("action_type") or job_meta.get("job_mode") or "").lower() == "csv_export"
    exported_files = summary.get("exported_files") or []
    export_file_rows: List[str] = []
    for ef in exported_files:
        if not isinstance(ef, dict):
            continue
        ef_name = str(ef.get("file_name") or "")
        ef_fmt = f"{ef.get('encoding') or 'utf-8-bom'}" + (f" · {str(ef.get('compression')).upper()}" if str(ef.get("compression") or "none") != "none" else "")
        ef_sha = str(ef.get("sha256") or "")[:16]
        export_file_rows.append(
            f"<tr><td><code>{esc(ef_name)}</code></td>"
            f"<td class='num'>{int(ef.get('rows') or 0):,}</td>"
            f"<td class='num'>{int(ef.get('bytes') or 0):,} B</td>"
            f"<td>{esc(ef_fmt)}</td>"
            f"<td><code>{esc(ef_sha or '-')}</code></td></tr>"
        )
    export_files_block = (
        f"<h3>CSV 导出文件明细 ({len(export_file_rows)} 个文件)</h3>"
        "<table><thead><tr><th>文件名</th><th>导出行数</th><th>文件体积</th><th>编码/压缩</th><th>SHA-256 (前16位)</th></tr></thead>"
        f"<tbody>{''.join(export_file_rows)}</tbody></table>"
        if export_file_rows
        else ""
    )
    row_kpi_label = "导出行数" if is_csv_export else "写入行数"

    meta_strip = ""
    if job_meta:
        meta_bits = [
            f"方言 {job_meta.get('src_db_type') or '-'} → {job_meta.get('tgt_db_type') or '-'}",
            f"写入策略 {job_meta.get('write_mode') or '-'}",
            f"并发 读{job_meta.get('reader_concurrency') or '-'} / 写{job_meta.get('writer_concurrency') or '-'} / {job_meta.get('table_concurrency') or '-'}表",
        ]
        if job_meta.get("started_at"):
            meta_bits.append(f"起止 {job_meta.get('started_at')} ~ {job_meta.get('finished_at') or '-'}")
        meta_strip = f"<div class='meta-strip'>{esc(' · '.join(meta_bits))}</div>"

    fallback_block = ""
    if fallback_reasons or sidecar_stderr:
        fb_items = "".join(f"<li><b>[降级]</b> {esc(str(x))}</li>" for x in fallback_reasons)
        se_items = "".join(f"<li><b>[Sidecar stderr]</b> <code>{esc(str(x))}</code></li>" for x in sidecar_stderr)
        fallback_block = f"<h3>引擎降级与 Sidecar 诊断</h3><ul class='fb-list'>{fb_items}{se_items}</ul>"

    diag_html_block = ""
    if diag_data:
        diag_parts: List[str] = []
        findings = diag_data.get("findings") or []
        if findings:
            f_cards = []
            for fd in findings:
                sev = str(fd.get("severity") or "info").lower()
                s_cls = "st-err" if sev == "high" else ("st-warn" if sev == "medium" else "st-muted")
                f_cards.append(
                    f"<div class='diag-card'>"
                    f"<div class='err-hd'><span class='pill {s_cls}'>{esc(sev.upper())}</span>"
                    f"<b>{esc(str(fd.get('title') or ''))}</b>"
                    f"<span class='pill st-muted'><code>{esc(str(fd.get('code') or ''))}</code></span></div>"
                    f"<div class='kv'>{esc(str(fd.get('evidence') or ''))}</div>"
                    f"<div class='hint'><b>建议：</b>{esc(str(fd.get('suggestion') or ''))}</div>"
                    f"</div>"
                )
            diag_parts.append("<h3>底层诊断性能剖析 · 瓶颈结论</h3>" + "".join(f_cards))

        phase_rows = diag_data.get("phase_breakdown") or []
        if phase_rows:
            p_trs = []
            for pr in phase_rows:
                pct = max(0.0, min(100.0, float(pr.get("pct_share") or 0.0)))
                p_trs.append(
                    f"<tr><td>{esc(str(pr.get('stage_label') or stage_label(pr.get('stage') or '')))}</td>"
                    f"<td class='num'>{int(pr.get('count') or 0):,}</td>"
                    f"<td class='num'>{int(pr.get('total_ms') or 0):,} ms</td>"
                    f"<td><div class='bar-wrap'><div class='bar-fill' style='width:{pct:.1f}%'></div></div> {pct:.1f}%</td>"
                    f"<td class='num'>{int(pr.get('max_ms') or 0):,} ms</td>"
                    f"<td class='num'>{int(pr.get('slow_count') or 0)} / {int(pr.get('error_count') or 0)}</td></tr>"
                )
            diag_parts.append(
                "<h3>阶段耗时分布 (多线程累计)</h3>"
                "<table><thead><tr><th>阶段</th><th>次数</th><th>累计耗时</th><th>占比</th><th>最大单次</th><th>慢/错</th></tr></thead>"
                f"<tbody>{''.join(p_trs)}</tbody></table>"
            )

        slow_shards = (diag_data.get("top_slow_shards") or diag_data.get("shard_profiles") or [])[:15]
        if slow_shards:
            sp_trs = []
            for sp in slow_shards:
                t_lbl = f"{sp.get('table_key') or '-'} / {sp.get('label') or ('#' + str(sp.get('shard_idx', '')))}"
                conn_ms = int(sp.get("connect_ms") or 0) + int(sp.get("pool_wait_ms") or 0)
                spill_ms = int(sp.get("spill_write_ms") or 0) + int(sp.get("spill_read_ms") or 0)
                sp_trs.append(
                    f"<tr><td><code>{esc(t_lbl)}</code></td>"
                    f"<td><span class='pill {'st-ok' if sp.get('status') == 'done' else 'st-err'}'>{esc(str(sp.get('status') or '-'))}</span></td>"
                    f"<td class='num'><b>{int(sp.get('elapsed_ms') or 0):,} ms</b></td>"
                    f"<td class='num'>{conn_ms:,} / {int(sp.get('read_ms') or 0):,} / {int(sp.get('write_ms') or 0):,} / {int(sp.get('commit_ms') or 0):,}</td>"
                    f"<td class='num'>{int(sp.get('backpressure_wait_ms') or 0):,} / {int(sp.get('lock_wait_ms') or 0):,} / {spill_ms:,}</td>"
                    f"<td class='num'>{int(sp.get('rows_done') or 0):,}</td></tr>"
                )
            diag_parts.append(
                "<h3>最慢分片耗时拆解 (ms)</h3>"
                "<table><thead><tr><th>表 / 分片</th><th>状态</th><th>总耗时</th><th>连/读/写/提交</th><th>反压/锁/中转</th><th>行数</th></tr></thead>"
                f"<tbody>{''.join(sp_trs)}</tbody></table>"
            )

        slow_ops = (diag_data.get("top_slow_ops") or [])[:20]
        if slow_ops:
            so_trs = []
            for op_ev in slow_ops:
                scope_lbl = " / ".join(x for x in (str(op_ev.get("table_key") or ""), str(op_ev.get("shard_label") or "")) if x)
                sql_det = (
                    f"<details class='sql-det'><summary>SQL</summary><pre>{esc(str(op_ev['sql']))}</pre></details>"
                    if op_ev.get("sql")
                    else ""
                )
                so_trs.append(
                    f"<tr><td class='num nowrap'><b>{int(op_ev.get('duration_ms') or 0):,} ms</b></td>"
                    f"<td class='nowrap'><span class='pill st-muted'>{esc(str(op_ev.get('source') or '').upper())}</span> <code>{esc(str(op_ev.get('op') or ''))}</code></td>"
                    f"<td><code>{esc(scope_lbl or '-')}</code></td>"
                    f"<td>{esc(str(op_ev.get('message') or ''))}{sql_det}</td></tr>"
                )
            diag_parts.append(
                "<h3>最慢底层动作 Top 20</h3>"
                "<table><thead><tr><th>耗时</th><th>通道 / 动作</th><th>对象</th><th>说明与 SQL</th></tr></thead>"
                f"<tbody>{''.join(so_trs)}</tbody></table>"
            )
        diag_html_block = "".join(diag_parts)

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"/>
<title>Data.O.G 数据迁移诊断与验收凭证 · {esc(str(receipt.get('receipt_id') or receipt.get('job_id') or ''))}</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC",sans-serif;background:#f5f5f7;color:#1d1d1f;margin:0;padding:28px}}
.card{{max-width:940px;margin:0 auto;background:#fff;border-radius:16px;padding:30px;box-shadow:0 8px 30px rgba(0,0,0,.06)}}
h1{{margin:0 0 6px;font-size:20px}} h3{{margin:22px 0 8px;font-size:15px}}
.meta{{color:#6e6e73;font-size:13px;margin-bottom:6px}}
.meta-strip{{color:#48484a;font-size:12px;background:#f5f5f7;padding:8px 12px;border-radius:10px;margin:10px 0 16px}}
.grid{{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:16px 0}}
.kpi{{background:#f5f5f7;border-radius:12px;padding:12px;text-align:center}}
.kpi b{{display:block;font-size:18px;font-variant-numeric:tabular-nums}} .kpi span{{font-size:12px;color:#6e6e73}}
table{{width:100%;border-collapse:collapse;font-size:12.5px;margin-top:8px}}
th,td{{padding:8px 10px;border-bottom:1px solid #e5e5ea;text-align:left;vertical-align:top}}
th{{color:#6e6e73;font-weight:600;background:#fafafa}} code{{font-family:ui-monospace,Menlo,monospace;font-size:12px;word-break:break-all}}
.num{{font-variant-numeric:tabular-nums}} .nowrap{{white-space:nowrap}}
.pill{{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:600;margin-right:4px}}
.st-ok{{background:#e8f8ee;color:#1b7f3b}} .st-err{{background:#fdecec;color:#c62828}} .st-warn{{background:#fff4e0;color:#9a5b00}} .st-muted{{background:#efeff4;color:#48484a}}
.err-card{{border:1px solid #f5c2c2;background:#fff9f9;border-radius:12px;padding:12px 14px;margin:10px 0}}
.err-hd{{display:flex;align-items:center;flex-wrap:wrap;gap:6px;margin-bottom:6px}}
.err-scope{{font-size:12px;color:#6e6e73;margin-bottom:6px}}
.err-msg{{margin:6px 0;padding:8px 10px;background:#fff;border:1px solid #f2dede;border-radius:8px;white-space:pre-wrap;word-break:break-word;font-family:ui-monospace,Menlo,monospace;font-size:12px;color:#9b1c1c}}
.kv{{font-size:12.5px;margin:4px 0;color:#3a3a3c}}
.hint{{font-size:12.5px;margin:8px 0 4px;padding:8px 10px;background:#fff8eb;border-left:3px solid #f59e0b;border-radius:6px;color:#78350f}}
.sub{{font-size:11.5px;margin-top:4px;color:#6e6e73}} .sub.err,.err{{color:#c62828}} .sub.warn{{color:#9a5b00}}
.sql-det{{margin-top:6px}} .sql-det summary{{cursor:pointer;font-size:12px;color:#0071e3}}
.sql-det pre{{margin:6px 0 0;padding:8px 10px;background:#f5f5f7;border-radius:8px;white-space:pre-wrap;word-break:break-word;font-size:11.5px;max-height:260px;overflow:auto}}
.fb-list{{font-size:12.5px;padding-left:18px;color:#48484a}}
.diag-card{{border:1px solid #d1d1d6;background:#fbfbfd;border-radius:12px;padding:12px 14px;margin:8px 0}}
.bar-wrap{{display:inline-block;width:90px;height:6px;background:#e5e5ea;border-radius:999px;vertical-align:middle;overflow:hidden;margin-right:6px}}
.bar-fill{{height:100%;background:#0071e3;border-radius:999px}}
.sha{{margin-top:24px;padding-top:14px;border-top:1px solid #e5e5ea;font-size:12px;color:#6e6e73;word-break:break-all}}
</style></head><body><div class="card">
<h1>Data.O.G 数据迁移诊断与验收凭证</h1>
<div class="meta">{esc(str(receipt.get('receipt_id') or receipt.get('job_id') or ''))} · {esc(str(receipt.get('source_label') or receipt.get('src_label') or ''))} → {esc(str(receipt.get('target_label') or receipt.get('tgt_label') or ''))} · {esc(str(receipt.get('created_at') or receipt.get('finished_at') or ''))}</div>
{meta_strip}
<div class="grid">
<div class="kpi"><b>{esc(str(receipt.get('status','')))}</b><span>作业状态</span></div>
<div class="kpi"><b>{int(summary.get('total_rows') if summary.get('total_rows') is not None else (receipt.get('rows_done') or 0)):,}</b><span>{row_kpi_label}</span></div>
<div class="kpi"><b>{esc(str(receipt.get('engine_used') or '-'))}</b><span>执行引擎</span></div>
<div class="kpi"><b>{int(receipt.get('elapsed_ms') or 0):,} ms</b><span>总耗时</span></div>
</div>
{export_files_block}
{diag_html_block}
{('<h3>异常诊断明细 (' + str(len(err_cards_html)) + ' 项)</h3>' + ''.join(err_cards_html)) if err_cards_html else ''}
{('<h3>失败分片清单 (' + str(len(shard_rows_html)) + ' 片)</h3><table><thead><tr><th>表对象</th><th>分片</th><th>分区 / 条件</th><th>进度 / 耗时</th><th>错误摘要</th></tr></thead><tbody>' + ''.join(shard_rows_html) + '</tbody></table>') if shard_rows_html else ''}
{fallback_block}
<h3>对象迁移明细</h3>
<table><thead><tr><th>表对象</th><th>写入行数</th><th>状态</th><th>通道</th></tr></thead><tbody>{''.join(rows_html) or '<tr><td colspan="4">无对象明细</td></tr>'}</tbody></table>
{('<h3>跨库轧差验收</h3><table><thead><tr><th>表对象</th><th>源行数</th><th>目标行数</th><th>差值</th><th>结论</th></tr></thead><tbody>' + ''.join(rec_rows) + '</tbody></table>') if rec_rows else ''}
{('<h3>执行时间线日志 (' + str(len(log_rows_html)) + ' 条)</h3><table><thead><tr><th>时间</th><th>级别</th><th>阶段</th><th>对象</th><th>日志内容</th></tr></thead><tbody>' + ''.join(log_rows_html) + '</tbody></table>') if log_rows_html else ''}
<div class="sha">SHA-256 完整性存证：<code>{esc(str(receipt.get('sha256_digest') or '-'))}</code> · 验签状态：{'有效' if receipt.get('digest_valid') else ('未生成' if not receipt.get('sha256_digest') else '异常')}</div>
</div></body></html>"""
