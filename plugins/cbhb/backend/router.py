"""渤海银行元数据模板导出插件 FastAPI 路由层 (router.py)."""

from __future__ import annotations

import json
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from starlette.concurrency import run_in_threadpool

from core.platform.context import PlatformContext, get_platform_context
from core.platform.http_utils import (
    MEDIA_TYPE_XLSX,
    file_download_response,
    json_error,
    run_tracked_task,
    run_tracked_upload,
)

from .schemas import (
    AiAdoptPayload,
    AiInferPreviewPayload,
    BatchTableUpdatePayload,
    BulkTableSavePayload,
    ExportExcelPayload,
    ExportPreflightPayload,
    RelationUpsertPayload,
    SchemaSettingsPayload,
    SchemaSyncPayload,
    TableConfigSavePayload,
    VocabUpdatePayload,
)
from .service import CbhbExportService

router = APIRouter(prefix="/api/modules/cbhb", tags=["cbhb"])


@router.get("/overview")
def api_overview(ctx: PlatformContext = Depends(get_platform_context)):
    return CbhbExportService(ctx).get_overview()


@router.get("/schema-workspace")
def api_schema_workspace(
    connection_id: str = Query(..., min_length=1),
    schema_name: str = Query(..., min_length=1),
    include_views: Optional[bool] = Query(default=None),
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        return CbhbExportService(ctx).get_schema_workspace(
            connection_id, schema_name, include_views_override=include_views
        )
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/schema-sync")
async def api_schema_sync(
    request: Request,
    payload: SchemaSyncPayload,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    svc = CbhbExportService(ctx)
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="同步库表元数据与约束",
        start_detail=f"准备同步 {payload.schema_name} 元数据",
        fn=svc.sync_schema_metadata,
        args=(payload.connection_id, payload.schema_name),
        kwargs={
            "table_names": payload.table_names,
            "force_refresh": payload.force_refresh,
            "include_views": payload.include_views,
        },
        count_fn=lambda r: (int(r.get("synced_tables") or 0), int(r.get("total_tables") or 0)),
    )


@router.get("/table-detail")
def api_table_detail(
    connection_id: str = Query(..., min_length=1),
    schema_name: str = Query(..., min_length=1),
    table_name: str = Query(..., min_length=1),
    force_refresh: bool = Query(default=False),
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        return CbhbExportService(ctx).get_table_detail(
            connection_id, schema_name, table_name, force_refresh=force_refresh
        )
    except Exception as exc:
        return json_error(str(exc), 400)


@router.put("/table-config")
def api_save_table_config(
    payload: TableConfigSavePayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        return CbhbExportService(ctx).save_table_config(payload.model_dump())
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/tables-batch-update")
def api_batch_update_tables(
    payload: BatchTableUpdatePayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        return CbhbExportService(ctx).batch_update_tables(
            payload.connection_id,
            payload.schema_name,
            payload.table_names,
            payload.updates,
            mode=payload.mode,
        )
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/tables-bulk-save")
def api_bulk_save_tables(
    payload: BulkTableSavePayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        return CbhbExportService(ctx).bulk_save_tables(
            payload.connection_id,
            payload.schema_name,
            [item.model_dump() for item in payload.items],
        )
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/ai-infer-preview")
async def api_ai_infer_preview(
    request: Request,
    payload: AiInferPreviewPayload,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    svc = CbhbExportService(ctx)
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="AI 批量推断元数据（预览）",
        start_detail=f"正在准备对 {len(payload.table_names)} 张表进行 AI 推断",
        fn=svc.ai_infer_preview,
        args=(payload.connection_id, payload.schema_name, payload.table_names),
        kwargs={
            "targets": payload.targets,
            "provider_id": payload.provider_id,
            "model": payload.model,
            "batch_size": payload.batch_size,
        },
        inject_cancel_check=True,
        count_fn=lambda r: (int(r.get("proposal_count") or 0), int(r.get("total_requested") or 0)),
    )


@router.post("/ai-adopt")
def api_ai_adopt(
    payload: AiAdoptPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        return CbhbExportService(ctx).ai_adopt(
            payload.connection_id,
            payload.schema_name,
            [item.model_dump() for item in payload.items],
            mode=payload.mode,
        )
    except Exception as exc:
        return json_error(str(exc), 400)


@router.get("/relations")
def api_list_relations(
    connection_id: str = Query(..., min_length=1),
    schema_name: str = Query(..., min_length=1),
    ctx: PlatformContext = Depends(get_platform_context),
):
    svc = CbhbExportService(ctx)
    return {"ok": True, "relations": svc.storage.list_relations(connection_id, schema_name)}


@router.post("/relations")
def api_create_relation(
    payload: RelationUpsertPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        item = CbhbExportService(ctx).storage.upsert_relation(
            payload.connection_id, payload.schema_name, payload.model_dump()
        )
        return {"ok": True, "relation": item}
    except Exception as exc:
        return json_error(str(exc), 400)


@router.put("/relations/{relation_id}")
def api_update_relation(
    relation_id: str,
    payload: RelationUpsertPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        item = CbhbExportService(ctx).storage.upsert_relation(
            payload.connection_id,
            payload.schema_name,
            payload.model_dump(),
            relation_id=relation_id,
        )
        return {"ok": True, "relation": item}
    except Exception as exc:
        return json_error(str(exc), 400)


@router.delete("/relations/{relation_id}")
def api_delete_relation(
    relation_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
):
    deleted = CbhbExportService(ctx).storage.delete_relation(relation_id)
    return {"ok": True, "deleted": deleted}


@router.get("/vocab")
def api_get_vocab(ctx: PlatformContext = Depends(get_platform_context)):
    svc = CbhbExportService(ctx)
    return {"ok": True, "vocab": svc.storage.get_vocab()}


@router.put("/vocab")
def api_save_vocab(
    payload: VocabUpdatePayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        vocab = CbhbExportService(ctx).storage.save_vocab(payload.vocab)
        return {"ok": True, "vocab": vocab}
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/vocab/reset")
def api_reset_vocab(ctx: PlatformContext = Depends(get_platform_context)):
    vocab = CbhbExportService(ctx).storage.reset_vocab()
    return {"ok": True, "vocab": vocab}


@router.put("/schema-settings")
def api_save_schema_settings(
    payload: SchemaSettingsPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        data = CbhbExportService(ctx).storage.save_schema_settings(
            payload.connection_id, payload.schema_name, payload.model_dump()
        )
        return {"ok": True, "schema_settings": data}
    except Exception as exc:
        return json_error(str(exc), 400)


_MAX_DDM_UPLOAD_BYTES = 50 * 1024 * 1024


@router.post("/import-ddm-preview")
async def api_import_ddm_preview(
    file: UploadFile = File(...),
    connection_id: str = Form(...),
    schema_name: str = Form(...),
    merge_mode: str = Form(default="overwrite"),
    source_schema: str = Form(default=""),
    match_scope: str = Form(default="matched_only"),
    sync_column_overrides: bool = Form(default=True),
    sync_relations: bool = Form(default=True),
    ctx: PlatformContext = Depends(get_platform_context),
):
    content = await file.read()
    if not content:
        return json_error("上传的 DDM 文件为空", 400)
    if len(content) > _MAX_DDM_UPLOAD_BYTES:
        return json_error("上传的 DDM 文件过大（上限 50MB）", 400)
    filename = str(file.filename or "ddm_template.xlsx")
    svc = CbhbExportService(ctx)
    try:
        return await run_in_threadpool(
            svc.preview_ddm_import,
            connection_id,
            schema_name,
            filename,
            content,
            merge_mode=merge_mode,
            source_schema=source_schema,
            match_scope=match_scope,
            sync_column_overrides=sync_column_overrides,
            sync_relations=sync_relations,
        )
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/import-history")
async def api_import_history(
    file: UploadFile = File(...),
    connection_id: str = Form(...),
    schema_name: str = Form(...),
    merge_mode: str = Form(default="fill_empty"),
    source_schema: str = Form(default=""),
    match_scope: str = Form(default="all"),
    selected_tables_json: str = Form(default=""),
    sync_column_overrides: bool = Form(default=True),
    sync_relations: bool = Form(default=True),
    sync_vocab: bool = Form(default=True),
    progress_id: str = Form(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    content = await file.read()
    if not content:
        return json_error("上传的 DDM 文件为空", 400)
    if len(content) > _MAX_DDM_UPLOAD_BYTES:
        return json_error("上传的 DDM 文件过大（上限 50MB）", 400)
    filename = str(file.filename or "history_template.xlsx")
    selected_tables: Optional[List[str]] = None
    if selected_tables_json and selected_tables_json.strip():
        try:
            parsed_sel = json.loads(selected_tables_json)
            if isinstance(parsed_sel, list):
                selected_tables = [str(x).strip() for x in parsed_sel if str(x or "").strip()]
        except Exception:
            return json_error("selected_tables_json 格式非法", 400)
    svc = CbhbExportService(ctx)
    return await run_tracked_upload(
        ctx=ctx,
        progress_id=progress_id,
        title="现有 DDM 模板导入与更新",
        fn=svc.import_history_excel,
        args=(connection_id, schema_name, filename, content),
        kwargs={
            "merge_mode": merge_mode,
            "source_schema": source_schema,
            "match_scope": match_scope,
            "selected_tables": selected_tables,
            "sync_column_overrides": sync_column_overrides,
            "sync_relations": sync_relations,
            "sync_vocab": sync_vocab,
        },
        count_fn=lambda r: (int(r.get("imported_tables") or 0), int(r.get("imported_tables") or 0)),
    )


@router.post("/export-preflight")
async def api_export_preflight(
    request: Request,
    payload: ExportPreflightPayload,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    svc = CbhbExportService(ctx)
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="导出前元数据补拉与体检",
        start_detail=f"正在检视 {payload.schema_name} 导出就绪度",
        fn=svc.export_preflight,
        args=(payload.connection_id, payload.schema_name),
        kwargs={
            "template_profile": payload.template_profile,
            "export_scope": payload.export_scope,
            "include_views": payload.include_views,
            "selected_tables": payload.selected_tables,
            "auto_fetch_uncached": payload.auto_fetch_uncached,
        },
        count_fn=lambda r: (
            int((r.get("stats") or {}).get("export_table_count") or 0),
            int((r.get("stats") or {}).get("export_table_count") or 0),
        ),
    )


@router.post("/export-excel")
async def api_export_excel(
    request: Request,
    payload: ExportExcelPayload,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    svc = CbhbExportService(ctx)
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="导出渤海银行元数据模板",
        start_detail=f"正在生成 {payload.schema_name} 元数据登记模板",
        fn=svc.export_excel_bytes,
        args=(payload.connection_id, payload.schema_name),
        kwargs={
            "template_profile": payload.template_profile,
            "export_scope": payload.export_scope,
            "include_views": payload.include_views,
            "include_non_pk_indexes": payload.include_non_pk_indexes,
            "fill_extended_std_cols": payload.fill_extended_std_cols,
            "selected_tables": payload.selected_tables,
            "auto_fetch_uncached": payload.auto_fetch_uncached,
        },
        count_fn=lambda r: (int((r[2] or {}).get("table_count") or 0), int((r[2] or {}).get("table_count") or 0)),
        detail_fn=lambda r: f"已导出 {r[1]}",
        response_fn=lambda r: file_download_response(
            r[0],
            r[1],
            media_type=MEDIA_TYPE_XLSX,
            ascii_fallback=r[1],
        ),
    )
