"""Data.O.G「数据迁移」插件 FastAPI 路由层 (router.py).

全部 @router.* 端点严格注入 Gate 2 依赖 `get_platform_context` 并声明完整类型注解。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator, Dict, Optional

from fastapi import APIRouter, Depends, File, Query, UploadFile
from fastapi.responses import StreamingResponse

from core.platform.context import PlatformContext, get_platform_context
from core.platform.http_utils import MEDIA_TYPE_HTML, MEDIA_TYPE_JSON, file_download_response, json_error

from .archive import inspect_archive
from .audit import get_receipt, list_receipts, render_receipt_html, render_receipt_log
from .csv_export import pick_local_export_output
from .csv_import import browse_local_csv_file, inspect_csv_file, save_uploaded_csv_fileobj
from .guard import WriteGuardBlockedError, list_connection_guards, update_connection_guard
from .index_guard import list_index_backups, restore_index_backup
from .schemas import (
    ArchiveInspectPayload,
    CompareImportPayload,
    CsvExportPickOutputPayload,
    CsvExportPreviewPayload,
    CsvExportRevealPayload,
    CsvInspectPayload,
    CsvPreviewMappedPayload,
    CsvSmartMatchPayload,
    DiagnosticSettingsPayload,
    GuardUpdatePayload,
    JobResumePayload,
    JobStartPayload,
    JobStopPayload,
    PlanRunPayload,
    PlanSavePayload,
    PreflightPayload,
    ReconcilePayload,
    ScheduleUpdatePayload,
    SidecarProbeConnPayload,
    SidecarSettingsPayload,
    SmartMatchPayload,
)
from .service import DataMigratorService, get_live_job_snapshot
from .sidecar_bridge import (
    MAX_SIDECAR_UPLOAD_BYTES,
    get_local_build_status,
    install_sidecar_binary,
    probe_sidecar_connection,
    probe_sidecar_status,
    run_sidecar_selftest,
    start_local_sidecar_build,
    update_sidecar_settings,
)

router = APIRouter(prefix="/api/modules/data_migrator", tags=["data_migrator"])


@router.get("/overview")
def api_overview(ctx: PlatformContext = Depends(get_platform_context)) -> Dict[str, Any]:
    return DataMigratorService(ctx).get_overview()


# ---------- 数据对比映射复用、目标表元数据探测与智能列配对 ----------

@router.get("/compare/catalog")
def api_compare_catalog(ctx: PlatformContext = Depends(get_platform_context)) -> Dict[str, Any]:
    return DataMigratorService(ctx).get_compare_catalog()


@router.post("/compare/import-specs")
def api_compare_import_specs(
    payload: CompareImportPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return DataMigratorService(ctx).import_compare_specs(
            link_id=payload.link_id,
            table_keys=payload.table_keys,
            reversed_direction=payload.reversed,
        )
    except Exception as exc:
        return json_error(str(exc), 400)


@router.get("/target/catalog")
def api_target_catalog(
    connection_id: str = Query(..., min_length=1),
    schema_name: str = Query(default=""),
    query: str = Query(default=""),
    limit: int = Query(default=500, ge=1, le=5000),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return DataMigratorService(ctx).get_target_catalog(
            connection_id,
            schema_name=schema_name,
            query=query,
            limit=limit,
        )
    except Exception as exc:
        return json_error(str(exc), 400)


@router.get("/target/table-meta")
def api_target_table_meta(
    connection_id: str = Query(..., min_length=1),
    schema_name: str = Query(default=""),
    table_name: str = Query(..., min_length=1),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return DataMigratorService(ctx).get_target_table_meta(connection_id, schema_name, table_name)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/mapping/smart-match")
def api_smart_match_columns(
    payload: SmartMatchPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return DataMigratorService(ctx).smart_match_table_columns(
            src_conn_id=payload.src_conn_id,
            src_schema=payload.src_schema,
            src_table=payload.src_table,
            tgt_conn_id=payload.tgt_conn_id,
            tgt_schema=payload.tgt_schema,
            tgt_table=payload.tgt_table,
        )
    except Exception as exc:
        return json_error(str(exc), 400)


# ---------- 环境分级与默认只读写入保护锁 ----------

@router.get("/guards")
def api_list_guards(ctx: PlatformContext = Depends(get_platform_context)) -> Dict[str, Any]:
    DataMigratorService(ctx)
    return {"ok": True, "items": list_connection_guards(ctx)}


@router.put("/guards/{connection_id}")
def api_update_guard(
    connection_id: str,
    payload: GuardUpdatePayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        DataMigratorService(ctx)
        item = update_connection_guard(
            ctx,
            connection_id,
            env_tier=payload.env_tier,
            write_locked=payload.write_locked,
            unlock_minutes=payload.unlock_minutes,
            note=payload.note,
        )
        return {"ok": True, "item": item, "items": list_connection_guards(ctx)}
    except Exception as exc:
        return json_error(str(exc), 400)


# ---------- Rust Sidecar 与引擎设置 ----------

@router.get("/sidecar")
def api_get_sidecar(ctx: PlatformContext = Depends(get_platform_context)) -> Dict[str, Any]:
    DataMigratorService(ctx)
    return {"ok": True, "sidecar": probe_sidecar_status(ctx.store, force_refresh=True)}


@router.put("/sidecar")
def api_update_sidecar(
    payload: SidecarSettingsPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        DataMigratorService(ctx)
        status = update_sidecar_settings(
            ctx.store,
            sidecar_path=payload.sidecar_path,
            enabled=payload.enabled,
            mask_salt=payload.mask_salt,
            default_archive_dir=payload.default_archive_dir,
        )
        return {"ok": True, "sidecar": status}
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/sidecar/upload")
async def api_upload_sidecar(
    file: UploadFile = File(...),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        DataMigratorService(ctx)
        raw = await file.read(MAX_SIDECAR_UPLOAD_BYTES + 1)
        if len(raw) > MAX_SIDECAR_UPLOAD_BYTES:
            return json_error("Rust Sidecar 二进制超过 64 MB 限制", 400)
        status = await asyncio.to_thread(install_sidecar_binary, ctx.store, file.filename or "", raw)
        return {"ok": True, "sidecar": status}
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/sidecar/build")
def api_build_sidecar(ctx: PlatformContext = Depends(get_platform_context)) -> Any:
    try:
        DataMigratorService(ctx)
        build_state = start_local_sidecar_build(ctx.store)
        return {"ok": True, "build_state": build_state}
    except Exception as exc:
        return json_error(str(exc), 400)


@router.get("/sidecar/build-status")
def api_build_sidecar_status(ctx: PlatformContext = Depends(get_platform_context)) -> Dict[str, Any]:
    DataMigratorService(ctx)
    bstate = get_local_build_status()
    sidecar = probe_sidecar_status(ctx.store, force_refresh=(bstate.get("status") == "done"))
    return {"ok": True, "build_state": bstate, "sidecar": sidecar}


@router.post("/sidecar/selftest")
def api_selftest_sidecar(ctx: PlatformContext = Depends(get_platform_context)) -> Any:
    try:
        DataMigratorService(ctx)
        res = run_sidecar_selftest(ctx.store)
        return {"ok": True, "selftest": res}
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/sidecar/probe-connection")
def api_probe_sidecar_connection(
    payload: SidecarProbeConnPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        DataMigratorService(ctx)
        res = probe_sidecar_connection(ctx, payload.connection_id)
        return {"ok": True, "probe": res}
    except Exception as exc:
        return json_error(str(exc), 400)


# ---------- 底层诊断模式配置与轨迹管理 ----------

@router.get("/diagnostic-settings")
def api_get_diagnostic_settings(ctx: PlatformContext = Depends(get_platform_context)) -> Dict[str, Any]:
    return {"ok": True, "diagnostic": DataMigratorService(ctx).get_diagnostic_settings()}


@router.put("/diagnostic-settings")
def api_update_diagnostic_settings(
    payload: DiagnosticSettingsPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        diag = DataMigratorService(ctx).update_diagnostic_settings(
            enabled=payload.enabled,
            slow_threshold_ms=payload.slow_threshold_ms,
            sample_interval_ms=payload.sample_interval_ms,
            capture_sql_preview=payload.capture_sql_preview,
        )
        return {"ok": True, "diagnostic": diag}
    except Exception as exc:
        return json_error(str(exc), 400)


@router.delete("/diagnostic-traces")
def api_purge_diagnostic_traces(
    keep_latest: int = Query(default=0, ge=0, le=100),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        res = DataMigratorService(ctx).purge_diagnostic_traces(keep_latest=keep_latest)
        return {"ok": True, **res}
    except Exception as exc:
        return json_error(str(exc), 400)


# ---------- 归档探测、大 CSV 探查与迁移前置体检 ----------


@router.post("/csv/browse")
async def api_browse_csv(ctx: PlatformContext = Depends(get_platform_context)) -> Any:
    try:
        DataMigratorService(ctx)
        return await asyncio.to_thread(browse_local_csv_file)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/csv/upload")
async def api_upload_csv(
    file: UploadFile = File(...),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        DataMigratorService(ctx)
        staged = await asyncio.to_thread(save_uploaded_csv_fileobj, ctx.store, file.filename or "import.csv", file.file)
        info = await asyncio.to_thread(inspect_csv_file, ctx.store, staged["upload_token"])
        return {"ok": True, **staged, "upload": staged, "csv": info}
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/csv/inspect")
async def api_inspect_csv(
    payload: CsvInspectPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        DataMigratorService(ctx)
        info = await asyncio.to_thread(
            inspect_csv_file,
            ctx.store,
            payload.file_path,
            encoding=payload.encoding,
            delimiter=payload.delimiter,
            quote_char=payload.quote_char,
            escape_char=payload.escape_char,
            has_header=payload.has_header,
            skip_rows=payload.skip_rows,
            null_values=payload.null_values,
            empty_as_null=payload.empty_as_null,
            trim_whitespace=payload.trim_whitespace,
            compression=payload.compression,
        )
        return {"ok": True, "csv": info}
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/csv/smart-match")
def api_csv_smart_match(
    payload: CsvSmartMatchPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return DataMigratorService(ctx).smart_match_csv_table_columns(
            file_path=payload.file_path,
            csv_columns=payload.csv_columns,
            csv_options=payload.csv_options,
            tgt_conn_id=payload.tgt_conn_id,
            tgt_schema=payload.tgt_schema,
            tgt_table=payload.tgt_table,
            mode=payload.mode,
        )
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/csv/preview-mapped")
async def api_csv_preview_mapped(
    payload: CsvPreviewMappedPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return await asyncio.to_thread(DataMigratorService(ctx).preview_csv_mapped, payload.model_dump())
    except Exception as exc:
        return json_error(str(exc), 400)


# ---------- 高速 CSV 导出：原生选址、预览校验、定位与流式下载 ----------


@router.post("/csv-export/pick-output")
async def api_csv_export_pick_output(
    payload: CsvExportPickOutputPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        DataMigratorService(ctx)
        return await asyncio.to_thread(
            pick_local_export_output,
            mode=payload.mode,
            default_name=payload.default_name,
        )
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/csv-export/preview")
async def api_csv_export_preview(
    payload: CsvExportPreviewPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return await asyncio.to_thread(DataMigratorService(ctx).preview_csv_export, payload.model_dump())
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/csv-export/reveal-output")
async def api_csv_export_reveal_output(
    payload: CsvExportRevealPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return await asyncio.to_thread(
            DataMigratorService(ctx).reveal_csv_export_output,
            job_id=payload.job_id,
            receipt_id=payload.receipt_id,
            file_index=payload.file_index,
        )
    except PermissionError as exc:
        return json_error(str(exc), 403)
    except FileNotFoundError as exc:
        return json_error(str(exc), 404)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.get("/jobs/{job_id}/csv-export/download")
def api_csv_export_download(
    job_id: str,
    part: Optional[int] = Query(default=None, ge=0, le=10000),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        stream_iter, media_type, _fname, headers = DataMigratorService(ctx).open_csv_export_download(
            job_id,
            part=part,
        )
        return StreamingResponse(stream_iter, media_type=media_type, headers=headers)
    except FileNotFoundError as exc:
        return json_error(str(exc), 404)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/archive/inspect")
def api_inspect_archive(
    payload: ArchiveInspectPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        DataMigratorService(ctx)
        info = inspect_archive(payload.archive_path, verify_checksums=payload.verify_checksums)
        return {"ok": True, "archive": info}
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/preflight")
def api_preflight(
    payload: PreflightPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return DataMigratorService(ctx).preflight(payload.model_dump())
    except Exception as exc:
        return json_error(str(exc), 400)


# ---------- 迁移作业生命周期：启动、实时遥测、双级停止、断点续跑 ----------

@router.post("/jobs/start")
def api_start_job(
    payload: JobStartPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return DataMigratorService(ctx).start_job(payload.model_dump())
    except WriteGuardBlockedError as exc:
        return json_error(str(exc), 403)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.get("/jobs/{job_id}")
def api_get_job(
    job_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    live_snap = get_live_job_snapshot(job_id)
    if live_snap is not None:
        return {"ok": True, "job": live_snap}
    try:
        return {"ok": True, "job": DataMigratorService(ctx).get_job_detail(job_id)}
    except Exception as exc:
        return json_error(str(exc), 404)


@router.get("/jobs/{job_id}/diagnostic-log")
def api_get_job_diagnostic_log(
    job_id: str,
    include_trace: bool = Query(default=True),
    max_events: int = Query(default=4000, ge=100, le=20000),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        report = DataMigratorService(ctx).get_diagnostic_report(
            job_id,
            include_trace=include_trace,
            max_events=max_events,
        )
        return {"ok": True, "report": report}
    except Exception as exc:
        return json_error(str(exc), 404)


@router.get("/jobs/{job_id}/diagnostic-log/download")
def api_download_job_diagnostic_log(
    job_id: str,
    fmt: str = Query(default="log"),
    scope: str = Query(default="all"),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    svc = DataMigratorService(ctx)
    fmt_low = str(fmt or "log").strip().lower()
    scope_low = str(scope or "all").strip().lower()
    suffix = "_slow_errors" if scope_low in ("slow_errors", "slow_and_errors", "issues") else ""
    try:
        report = svc.get_diagnostic_report(job_id, include_trace=True, max_events=12000)
    except Exception as exc:
        return json_error(str(exc), 404)
    base_name = str(report.get("receipt_id") or report.get("job_id") or job_id)
    if fmt_low == "jsonl":
        jsonl_bytes = svc.export_diagnostic_jsonl(job_id, scope=scope_low).encode("utf-8")
        return file_download_response(
            jsonl_bytes,
            f"{base_name}_diagnostic{suffix}.jsonl",
            media_type="application/x-ndjson; charset=utf-8",
        )
    if fmt_low == "json":
        raw = json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8")
        return file_download_response(raw, f"{base_name}_diagnostic{suffix}.json", media_type=MEDIA_TYPE_JSON)
    if fmt_low == "html":
        html_bytes = render_receipt_html(report, scope=scope_low).encode("utf-8")
        return file_download_response(html_bytes, f"{base_name}_diagnostic{suffix}.html", media_type=MEDIA_TYPE_HTML)
    if fmt_low in ("md", "markdown"):
        md_bytes = render_receipt_log(report, fmt="md", scope=scope_low).encode("utf-8")
        return file_download_response(md_bytes, f"{base_name}_diagnostic{suffix}.md", media_type="text/markdown; charset=utf-8")
    txt_bytes = render_receipt_log(report, fmt="log", scope=scope_low).encode("utf-8")
    ext = "txt" if fmt_low == "txt" else "log"
    return file_download_response(txt_bytes, f"{base_name}_diagnostic{suffix}.{ext}", media_type="text/plain; charset=utf-8")


@router.get("/jobs/{job_id}/events")
async def api_job_events(
    job_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
) -> StreamingResponse:
    async def _gen() -> AsyncIterator[str]:
        tick = 0
        while True:
            snap = get_live_job_snapshot(job_id)
            if snap is None:
                try:
                    snap = await asyncio.to_thread(lambda: DataMigratorService(ctx).get_job_detail(job_id))
                except Exception as exc:
                    yield f"event: error\ndata: {json.dumps({'error': str(exc)}, ensure_ascii=False)}\n\n"
                    return
            yield f"event: progress\ndata: {json.dumps(snap, ensure_ascii=False)}\n\n"
            if snap.get("status") != "running":
                yield f"event: done\ndata: {json.dumps(snap, ensure_ascii=False)}\n\n"
                return
            tick += 1
            if tick % 12 == 0:
                yield ": heartbeat\n\n"
            await asyncio.sleep(0.25)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/jobs/{job_id}/stop")
def api_stop_job(
    job_id: str,
    payload: JobStopPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return DataMigratorService(ctx).stop_job(job_id, mode=payload.mode)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/jobs/{job_id}/resume")
def api_resume_job(
    job_id: str,
    payload: JobResumePayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return DataMigratorService(ctx).resume_job(
            job_id,
            mode=payload.mode,
            run_sync=payload.run_sync,
            diagnostic_mode=payload.diagnostic_mode,
        )
    except WriteGuardBlockedError as exc:
        return json_error(str(exc), 403)
    except Exception as exc:
        return json_error(str(exc), 400)


# ---------- 跨库轧差核对 ----------

@router.post("/reconcile")
def api_reconcile(
    payload: ReconcilePayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return DataMigratorService(ctx).reconcile(payload.model_dump())
    except Exception as exc:
        return json_error(str(exc), 400)


# ---------- 可复用方案集、轻定时与 Sidecar CLI 导出 ----------

@router.get("/plans")
def api_list_plans(ctx: PlatformContext = Depends(get_platform_context)) -> Dict[str, Any]:
    return {"ok": True, "items": DataMigratorService(ctx).list_plans()}


@router.post("/plans")
def api_save_plan(
    payload: PlanSavePayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        item = DataMigratorService(ctx).save_plan(payload.model_dump())
        return {"ok": True, "item": item}
    except Exception as exc:
        return json_error(str(exc), 400)


@router.delete("/plans/{plan_id}")
def api_delete_plan(
    plan_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Dict[str, Any]:
    deleted = DataMigratorService(ctx).delete_plan(plan_id)
    return {"ok": True, "deleted": deleted}


@router.post("/plans/{plan_id}/run")
def api_run_plan(
    plan_id: str,
    payload: PlanRunPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return DataMigratorService(ctx).run_plan(
            plan_id,
            variables=payload.variables,
            run_sync=payload.run_sync,
            diagnostic_mode=payload.diagnostic_mode,
        )
    except WriteGuardBlockedError as exc:
        return json_error(str(exc), 403)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/plans/{plan_id}/refresh-compare")
def api_refresh_plan_compare(
    plan_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return DataMigratorService(ctx).refresh_plan_from_compare(plan_id)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.get("/plans/{plan_id}/cli-export")
def api_export_plan_cli(
    plan_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return {"ok": True, "bundle": DataMigratorService(ctx).export_plan_cli(plan_id)}
    except Exception as exc:
        return json_error(str(exc), 404)


@router.put("/plans/{plan_id}/schedule")
def api_update_schedule(
    plan_id: str,
    payload: ScheduleUpdatePayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        sched = DataMigratorService(ctx).update_schedule(plan_id, payload.model_dump())
        return {"ok": True, "schedule": sched}
    except Exception as exc:
        return json_error(str(exc), 400)


# ---------- 审计回执账本与防丢索引恢复 ----------

@router.get("/receipts")
def api_list_receipts(
    limit: int = Query(default=60, ge=1, le=300),
    action_type: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Dict[str, Any]:
    DataMigratorService(ctx)
    items = list_receipts(ctx.store, limit=limit, action_type=action_type)
    pending_indexes = list_index_backups(ctx.store, pending_only=True)
    return {"ok": True, "items": items, "pending_indexes": pending_indexes}


@router.get("/receipts/{receipt_id}/download")
def api_download_receipt(
    receipt_id: str,
    fmt: str = Query(default="html"),
    scope: str = Query(default="all"),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    svc = DataMigratorService(ctx)
    rcp = get_receipt(ctx.store, receipt_id)
    if not rcp:
        return json_error(f"未找到回执记录: {receipt_id}", 404)
    fmt_low = str(fmt or "html").strip().lower()
    scope_low = str(scope or "all").strip().lower()
    suffix = "_slow_errors" if scope_low in ("slow_errors", "slow_and_errors", "issues") else ""
    if fmt_low == "jsonl":
        jsonl_bytes = svc.export_diagnostic_jsonl(receipt_id, scope=scope_low).encode("utf-8")
        return file_download_response(
            jsonl_bytes,
            f"{rcp['receipt_id']}{suffix}.jsonl",
            media_type="application/x-ndjson; charset=utf-8",
        )
    enriched = svc.enrich_receipt_diagnostics(rcp, include_trace=True, max_events=12000)
    if fmt_low == "json":
        raw = json.dumps(enriched, ensure_ascii=False, indent=2).encode("utf-8")
        return file_download_response(raw, f"{enriched['receipt_id']}{suffix}.json", media_type=MEDIA_TYPE_JSON)
    if fmt_low in ("log", "txt"):
        txt_bytes = render_receipt_log(enriched, fmt="log", scope=scope_low).encode("utf-8")
        ext = "txt" if fmt_low == "txt" else "log"
        return file_download_response(txt_bytes, f"{enriched['receipt_id']}{suffix}.{ext}", media_type="text/plain; charset=utf-8")
    if fmt_low in ("md", "markdown"):
        md_bytes = render_receipt_log(enriched, fmt="md", scope=scope_low).encode("utf-8")
        return file_download_response(md_bytes, f"{enriched['receipt_id']}{suffix}.md", media_type="text/markdown; charset=utf-8")
    html_bytes = render_receipt_html(enriched, scope=scope_low).encode("utf-8")
    return file_download_response(html_bytes, f"{enriched['receipt_id']}{suffix}.html", media_type=MEDIA_TYPE_HTML)


@router.get("/index-backups")
def api_list_index_backups(
    pending_only: bool = Query(default=False),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Dict[str, Any]:
    DataMigratorService(ctx)
    return {"ok": True, "items": list_index_backups(ctx.store, pending_only=pending_only)}


@router.post("/index-backups/{backup_id}/restore")
def api_restore_index_backup(
    backup_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        DataMigratorService(ctx)
        res = restore_index_backup(ctx, backup_id)
        return {"ok": True, "result": res}
    except Exception as exc:
        return json_error(str(exc), 400)
