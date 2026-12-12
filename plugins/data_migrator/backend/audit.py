"""不可篡改 SHA-256 审计回执账本 (audit.py)."""

from __future__ import annotations

import datetime
import hashlib
import html
import json
import uuid
from typing import Any, Dict, List, Optional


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
            WHERE job_id = ? AND action_type IN ('migration', 'archive_restore', 'archive_export')
            """,
            (json.dumps(reconcile_result, ensure_ascii=False), job_id),
        )


def render_receipt_html(receipt: Dict[str, Any]) -> str:
    """生成独立可归档打印的 Apple Pay 风格离线验收 HTML 凭证."""
    esc = html.escape
    summary = receipt.get("summary") or {}
    reconcile = receipt.get("reconcile") or {}
    tables = summary.get("tables") or []
    rows_html = []
    for t in tables:
        rows_html.append(
            f"<tr><td><code>{esc(str(t.get('table_key') or ''))}</code></td>"
            f"<td>{int(t.get('rows_done') or 0):,}</td>"
            f"<td>{esc(str(t.get('status') or ''))}</td>"
            f"<td>{esc(str(t.get('highway') or ''))}</td></tr>"
        )
    rec_rows = []
    for rt in reconcile.get("tables") or []:
        rec_rows.append(
            f"<tr><td><code>{esc(str(rt.get('table_key') or ''))}</code></td>"
            f"<td>{rt.get('source_rows', '-')}</td><td>{rt.get('target_rows', '-')}</td>"
            f"<td>{rt.get('row_diff', '-')}</td><td>{'一致' if rt.get('matched') else '存在差异'}</td></tr>"
        )
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"/>
<title>Data.O.G 数据迁移验收凭证 · {esc(str(receipt.get('receipt_id', '')))}</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC",sans-serif;background:#f5f5f7;color:#1d1d1f;margin:0;padding:32px}}
.card{{max-width:780px;margin:0 auto;background:#fff;border-radius:16px;padding:32px;box-shadow:0 8px 30px rgba(0,0,0,.06)}}
h1{{margin:0 0 6px;font-size:20px}} .meta{{color:#6e6e73;font-size:13px;margin-bottom:20px}}
.grid{{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:20px 0}}
.kpi{{background:#f5f5f7;border-radius:12px;padding:12px;text-align:center}}
.kpi b{{display:block;font-size:18px;font-variant-numeric:tabular-nums}} .kpi span{{font-size:12px;color:#6e6e73}}
table{{width:100%;border-collapse:collapse;font-size:13px;margin-top:12px}}
th,td{{padding:9px 10px;border-bottom:1px solid #e5e5ea;text-align:left}}
th{{color:#6e6e73;font-weight:600}} code{{font-family:ui-monospace,Menlo,monospace}}
.sha{{margin-top:24px;padding-top:14px;border-top:1px solid #e5e5ea;font-size:12px;color:#6e6e73;word-break:break-all}}
</style></head><body><div class="card">
<h1>Data.O.G 数据迁移验收凭证</h1>
<div class="meta">{esc(str(receipt.get('receipt_id','')))} · {esc(str(receipt.get('source_label','')))} → {esc(str(receipt.get('target_label','')))} · {esc(str(receipt.get('created_at','')))}</div>
<div class="grid">
<div class="kpi"><b>{esc(str(receipt.get('status','')))}</b><span>作业状态</span></div>
<div class="kpi"><b>{int(summary.get('total_rows') or 0):,}</b><span>写入行数</span></div>
<div class="kpi"><b>{esc(str(receipt.get('engine_used') or '-'))}</b><span>执行引擎</span></div>
<div class="kpi"><b>{int(receipt.get('elapsed_ms') or 0)} ms</b><span>总耗时</span></div>
</div>
<h3>对象迁移明细</h3>
<table><thead><tr><th>表对象</th><th>写入行数</th><th>状态</th><th>通道</th></tr></thead><tbody>{''.join(rows_html) or '<tr><td colspan="4">无对象明细</td></tr>'}</tbody></table>
{('<h3>跨库轧差验收</h3><table><thead><tr><th>表对象</th><th>源行数</th><th>目标行数</th><th>差值</th><th>结论</th></tr></thead><tbody>' + ''.join(rec_rows) + '</tbody></table>') if rec_rows else ''}
<div class="sha">SHA-256 完整性存证：<code>{esc(str(receipt.get('sha256_digest','')))}</code> · 验签状态：{'有效' if receipt.get('digest_valid') else '异常'}</div>
</div></body></html>"""
