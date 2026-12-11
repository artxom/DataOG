"""跨环境五虚拟列数标比对中心 API 路由 (/api/modules/cross_comparator)."""

from __future__ import annotations

import asyncio
import json
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import StreamingResponse

from core.platform.context import PlatformContext, get_platform_context
from core.platform.http_utils import (
    MEDIA_TYPE_HTML,
    MEDIA_TYPE_JSON,
    MEDIA_TYPE_XLSX,
    file_download_response,
    json_error,
    run_tracked_task,
    run_tracked_upload,
)
from modules.cross_comparator.lineage_service import LineageAnalyzerService
from modules.cross_comparator.reconcile_engine import DataReconcileEngine, get_reconcile_hub
from modules.cross_comparator.reconcile_export import (
    build_reconcile_receipt_html_bytes,
    build_reconcile_receipt_xlsx_bytes,
)
from modules.cross_comparator.schemas import (
    AutoAssignPairsPayload,
    AutoMatchColumnsPayload,
    BatchCreatePairsPayload,
    BatchDeletePairsPayload,
    BatchMovePairsPayload,
    BindRoleConnectionPayload,
    CommitLineageSessionPayload,
    CreateLineageSessionPayload,
    CreateLinkPayload,
    ExtractFilterParamsPayload,
    LineageFollowupPayload,
    MarkTerminalTablePayload,
    PrefetchPairsPayload,
    PushToMigratorPayload,
    SaveCrossBindingsPayload,
    SaveCrossPairingsPayload,
    StartReconcileRunPayload,
    SuggestPairsPayload,
    SupplyUpstreamScriptPayload,
    UpdateLinkPayload,
    UpdateTablePairConfigPayload,
)
from modules.cross_comparator.service import CrossComparatorService
from modules.cross_comparator.whitelist import extract_filter_params, list_whitelist_presets

router = APIRouter(prefix="/api/modules/cross_comparator", tags=["cross_comparator"])


@router.get("/overview")
async def api_cross_overview(
    request: Request,
    table_key: Optional[str] = Query(default=None),
    link_id: Optional[str] = Query(default=None),
    force_refresh: bool = Query(default=False),
    source_schema: Optional[str] = Query(default=None),
    source_table: Optional[str] = Query(default=None),
    target_schema: Optional[str] = Query(default=None),
    target_table: Optional[str] = Query(default=None),
    format_profile: str = Query(default="AUTO"),
    source_format_profile: str = Query(default="AUTO"),
    target_format_profile: str = Query(default="AUTO"),
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="加载数据比对",
        start_detail="正在读取比对链路、数据源连接与已保存映射表对...",
        fn=CrossComparatorService(ctx).get_overview_state,
        kwargs={
            "selected_table_key": table_key,
            "link_id": link_id,
            "force_refresh": force_refresh,
            "source_schema": source_schema,
            "source_table": source_table,
            "target_schema": target_schema,
            "target_table": target_table,
            "format_profile": format_profile,
            "source_format_profile": source_format_profile,
            "target_format_profile": target_format_profile,
        },
        finish_stage="比对就绪",
        detail_fn=lambda r: (
            f"已就绪 [{r.get('active_table_key') or source_table or target_table}]（{len(((r.get('active_comparison') or {}).get('dual_rows') or []))} 条比对行）"
            if (r.get("active_table_key") or source_table or target_table)
            else f"已加载 {len(r.get('tables') or [])} 对已保存映射"
        ),
        count_fn=lambda r: (
            len(((r.get("active_comparison") or {}).get("dual_rows") or [])),
            len(((r.get("active_comparison") or {}).get("dual_rows") or [])),
        ),
    )


@router.get("/compare-pair")
async def api_cross_compare_pair(
    request: Request,
    table_key: Optional[str] = Query(default=None),
    std_table_key: Optional[str] = Query(default=None),
    force_refresh: bool = Query(default=False),
    source_schema: Optional[str] = Query(default=None),
    source_table: Optional[str] = Query(default=None),
    target_schema: Optional[str] = Query(default=None),
    target_table: Optional[str] = Query(default=None),
    format_profile: str = Query(default="AUTO"),
    source_format_profile: str = Query(default="AUTO"),
    target_format_profile: str = Query(default="AUTO"),
    source_connection_id: Optional[str] = Query(default=None),
    target_connection_id: Optional[str] = Query(default=None),
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    eff_key = table_key if table_key is not None else std_table_key
    label = eff_key or target_table or source_table or "当前表对"
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="切换比对表对",
        start_detail=f"正在对比 [{label}] 元数据与数据标准...",
        fn=CrossComparatorService(ctx).compare_pair_lightweight,
        kwargs={
            "selected_table_key": eff_key,
            "force_refresh": force_refresh,
            "source_schema": source_schema,
            "source_table": source_table,
            "target_schema": target_schema,
            "target_table": target_table,
            "format_profile": format_profile,
            "source_format_profile": source_format_profile,
            "target_format_profile": target_format_profile,
            "source_connection_id": source_connection_id,
            "target_connection_id": target_connection_id,
        },
        finish_stage="比对就绪",
        detail_fn=lambda r: (
            f"已就绪 [{r.get('active_table_key') or target_table or source_table}]（{len(((r.get('active_comparison') or {}).get('dual_rows') or []))} 条比对行）"
            if (r.get("active_table_key") or target_table or source_table)
            else "比对表对就绪"
        ),
        count_fn=lambda r: (
            len(((r.get("active_comparison") or {}).get("dual_rows") or [])),
            len(((r.get("active_comparison") or {}).get("dual_rows") or [])),
        ),
    )


@router.get("/pairs/search")
def api_cross_search_pairs(
    keyword: str = Query(default=""),
    limit: int = Query(default=200, ge=1, le=500),
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        return CrossComparatorService(ctx).search_saved_pairs(keyword=keyword, limit=limit)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/prefetch-pairs")
async def api_cross_prefetch_pairs(
    request: Request,
    payload: Optional[PrefetchPairsPayload] = None,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    max_pairs = payload.max_pairs if payload else 60
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="预热元数据缓存",
        start_detail=f"正在批量预热前 {max_pairs} 对映射表结构...",
        fn=CrossComparatorService(ctx).prefetch_saved_pairs,
        kwargs={"max_pairs": max_pairs},
        finish_stage="预热完成",
        detail_fn=lambda r: (
            f"源端 {r.get('prefetched_source', 0)} 表 / 目标端 {r.get('prefetched_target', 0)} 表已就绪"
        ),
        warning_fn=lambda r: "；".join(r.get("warnings") or []),
        count_fn=lambda r: (
            int(r.get("prefetched_source") or 0) + int(r.get("prefetched_target") or 0),
            int(r.get("prefetched_source") or 0) + int(r.get("prefetched_target") or 0),
        ),
    )


@router.post("/bind-role")
async def api_cross_bind_role(
    payload: BindRoleConnectionPayload,
    request: Request,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    side_label = "来源库" if (payload.role or "").strip().lower() == "source" else "目标库"
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title=f"绑定{side_label}连接",
        start_detail=f"正在配置{side_label}数据源并刷新比对视图...",
        fn=CrossComparatorService(ctx).bind_role_connection,
        args=(payload.role, payload.connection_id),
        kwargs={
            "active_table_key": payload.active_table_key,
            "auto_refresh": payload.auto_refresh,
        },
        finish_stage="绑定完成",
        default_detail="数据源绑定完成",
    )


@router.post("/bindings/save")
def api_cross_save_bindings(
    payload: SaveCrossBindingsPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        return CrossComparatorService(ctx).save_bindings(
            std_table_key=payload.std_table_key,
            source_schema=payload.source_schema,
            source_table=payload.source_table,
            target_schema=payload.target_schema,
            target_table=payload.target_table,
            column_bindings=payload.column_bindings,
            force_refresh=payload.force_refresh,
        )
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/standard/upload")
async def api_cross_upload_standard(
    file: UploadFile = File(...),
    progress_id: str = Form(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    raw = await file.read()
    return await run_tracked_upload(
        ctx=ctx,
        progress_id=progress_id,
        title="解析跨环境标准与绑定配置",
        fn=CrossComparatorService(ctx).import_standard_or_bundle,
        args=(file.filename or "standard.xlsx", raw),
        default_detail="导入完成",
    )


@router.post("/standard/sync-from-migrator")
def api_cross_sync_from_migrator(ctx: PlatformContext = Depends(get_platform_context)):
    try:
        return CrossComparatorService(ctx).sync_standards_from_migrator()
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/standard/clear")
def api_cross_clear_standards(ctx: PlatformContext = Depends(get_platform_context)):
    ctx.store.clear_cross_standards()
    return CrossComparatorService(ctx).get_overview_state()


@router.get("/bindings/export.json")
def api_cross_export_json(ctx: PlatformContext = Depends(get_platform_context)):
    bundle = ctx.store.export_cross_bindings_bundle()
    content = json.dumps(bundle, ensure_ascii=False, indent=2).encode("utf-8")
    return file_download_response(
        content,
        "DataOG_跨环境三方数标绑定配置包.json",
        media_type=MEDIA_TYPE_JSON,
        ascii_fallback="bindings.json",
    )


@router.get("/bindings/export.xlsx")
def api_cross_export_xlsx(
    table_key: Optional[str] = Query(default=None),
    ctx: PlatformContext = Depends(get_platform_context),
):
    content = CrossComparatorService(ctx).export_comparison_excel_bytes(
        std_table_key=table_key or None
    )
    return file_download_response(
        content,
        "DataOG_跨环境三栏数标比对与绑定报告.xlsx",
        media_type=MEDIA_TYPE_XLSX,
        ascii_fallback="cross_report.xlsx",
    )


@router.get("/report.xlsx")
async def api_cross_report_xlsx(
    request: Request,
    format_profile: str = Query(default="AUTO"),
    source_format_profile: str = Query(default="AUTO"),
    target_format_profile: str = Query(default="AUTO"),
    source_schemas: str = Query(default=""),
    target_schemas: str = Query(default=""),
    only_bound_tables: bool = Query(default=True),
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="导出跨环境库级比对报告 (.xlsx)",
        start_detail="正在汇总已保存映射表对与推荐同名表，构建单 Sheet Excel...",
        fn=CrossComparatorService(ctx).export_cross_report_excel_bytes,
        kwargs={
            "format_profile": format_profile,
            "source_format_profile": source_format_profile,
            "target_format_profile": target_format_profile,
            "source_schemas": source_schemas,
            "target_schemas": target_schemas,
            "only_bound_tables": only_bound_tables,
        },
        finish_stage="导出完成",
        default_detail="跨环境库级比对报告 (.xlsx) 已生成",
        response_fn=lambda raw: file_download_response(
            raw,
            "DataOG_跨环境库级比对报告.xlsx",
            media_type=MEDIA_TYPE_XLSX,
            ascii_fallback="cross_db_report.xlsx",
        ),
    )


@router.get("/report.html")
async def api_cross_report_html(
    request: Request,
    format_profile: str = Query(default="AUTO"),
    source_format_profile: str = Query(default="AUTO"),
    target_format_profile: str = Query(default="AUTO"),
    source_schemas: str = Query(default=""),
    target_schemas: str = Query(default=""),
    only_bound_tables: bool = Query(default=True),
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="导出跨环境离线网页报告 (.html)",
        start_detail="正在构建跨环境五虚拟列离线交互网页与推荐同名清单...",
        fn=CrossComparatorService(ctx).export_cross_report_html_bytes,
        kwargs={
            "format_profile": format_profile,
            "source_format_profile": source_format_profile,
            "target_format_profile": target_format_profile,
            "source_schemas": source_schemas,
            "target_schemas": target_schemas,
            "only_bound_tables": only_bound_tables,
        },
        finish_stage="导出完成",
        default_detail="跨环境离线交互网页报告 (.html) 已生成，支持离线查阅五栏视图与导出 Excel",
        response_fn=lambda raw: file_download_response(
            raw,
            "DataOG_跨环境库级比对离线报告.html",
            media_type=MEDIA_TYPE_HTML,
            ascii_fallback="cross_db_report.html",
        ),
    )


@router.post("/push-to-migrator")
async def api_cross_push_to_migrator(
    payload: PushToMigratorPayload,
    request: Request,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="推送贯标规则",
        start_detail="正在抽取目标库已绑标规则并推送至单库贯标执行台...",
        fn=CrossComparatorService(ctx).push_to_migrator,
        kwargs={
            "std_table_key": payload.std_table_key or None,
            "format_profile": payload.format_profile,
            "source_format_profile": payload.source_format_profile,
            "target_format_profile": payload.target_format_profile,
        },
        finish_stage="推送完成",
        detail_fn=lambda r: str(
            r.get("message") or f"已推送 {r.get('pushed_count', 0)} 条规则"
        ),
        count_fn=lambda r: (
            int(r.get("pushed_count") or 0),
            int(r.get("pushed_count") or 0),
        ),
    )


@router.post("/pairings/save")
async def api_cross_save_pairings(
    payload: SaveCrossPairingsPayload,
    request: Request,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="保存跨环境映射",
        start_detail=f"正在持久化 {len(payload.pairings)} 条字段映射与数标绑定...",
        fn=CrossComparatorService(ctx).save_pairings,
        kwargs={
            "std_table_key": payload.std_table_key,
            "source_schema": payload.source_schema,
            "source_table": payload.source_table,
            "target_schema": payload.target_schema,
            "target_table": payload.target_table,
            "pairings": payload.pairings,
            "format_profile": payload.format_profile,
            "source_format_profile": payload.source_format_profile,
            "target_format_profile": payload.target_format_profile,
            "force_refresh": payload.force_refresh,
            "sync_to_field_bindings": payload.sync_to_field_bindings,
            "link_id": payload.link_id,
            "lineage_mode": payload.lineage_mode,
            "key_columns": payload.key_columns,
            "filter_sql": payload.filter_sql,
            "source_filter_sql": payload.source_filter_sql,
            "target_filter_sql": payload.target_filter_sql,
        },
        finish_stage="保存完成",
        default_detail="字段映射关系已保存",
        count_fn=lambda _r: (len(payload.pairings), len(payload.pairings)),
    )


@router.post("/pairings/preview")
async def api_cross_pairings_preview(
    file: UploadFile = File(...),
    link_id: str = Form(default=""),
    env_map_json: str = Form(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        raw = await file.read()
        env_map = None
        if env_map_json and env_map_json.strip():
            parsed_map = json.loads(env_map_json)
            if isinstance(parsed_map, dict):
                env_map = {str(k): str(v) for k, v in parsed_map.items()}
        return CrossComparatorService(ctx).preview_pairings_excel(
            filename=file.filename or "pairings.xlsx",
            content=raw,
            link_id=link_id or None,
            env_connection_map=env_map,
        )
    except Exception as exc:
        return json_error(str(exc), 400)


@router.get("/pairings/template.xlsx")
def api_cross_pairings_template(
    table_key: str = Query(default=""),
    source_schema: str = Query(default=""),
    source_table: str = Query(default=""),
    target_schema: str = Query(default=""),
    target_table: str = Query(default=""),
    link_id: str = Query(default=""),
    export_link_all: bool = Query(default=False),
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        content = CrossComparatorService(ctx).generate_pairing_template_bytes(
            std_table_key=table_key,
            source_schema=source_schema,
            source_table=source_table,
            target_schema=target_schema,
            target_table=target_table,
            link_id=link_id,
            export_link_all=export_link_all,
        )
        return file_download_response(
            content,
            "DataOG_跨环境字段映射铺底模板.xlsx",
            media_type=MEDIA_TYPE_XLSX,
            ascii_fallback="cross_pairings_template.xlsx",
        )
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/pairings/upload")
async def api_cross_pairings_upload(
    file: UploadFile = File(...),
    format_profile: str = Form(default="AUTO"),
    source_format_profile: str = Form(default="AUTO"),
    target_format_profile: str = Form(default="AUTO"),
    link_id: str = Form(default=""),
    env_map_json: str = Form(default=""),
    progress_id: str = Form(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    raw = await file.read()
    env_map = None
    if env_map_json and env_map_json.strip():
        try:
            parsed_map = json.loads(env_map_json)
            if isinstance(parsed_map, dict):
                env_map = {str(k): str(v) for k, v in parsed_map.items()}
        except Exception:
            env_map = None
    return await run_tracked_upload(
        ctx=ctx,
        progress_id=progress_id,
        title="解析字段映射铺底表",
        fn=CrossComparatorService(ctx).upload_pairings_excel,
        kwargs={
            "filename": file.filename or "cross_pairings.xlsx",
            "content": raw,
            "format_profile": format_profile,
            "source_format_profile": source_format_profile,
            "target_format_profile": target_format_profile,
            "link_id": link_id or None,
            "env_connection_map": env_map,
        },
        default_detail="映射铺底完成",
        count_fn=lambda r: (
            int(r.get("imported_count", 0)),
            int(r.get("imported_count", 0)),
        ),
    )


# =============================================================================
# v5.0.0 比对链路 / 表对管理 / 智能自动配对 / 白名单预设
# =============================================================================


@router.get("/links")
def api_cmp_list_links(ctx: PlatformContext = Depends(get_platform_context)):
    svc = CrossComparatorService(ctx)
    links = svc.list_links()
    active = svc.resolve_active_link()
    return {"ok": True, "links": links, "active_link": active}


@router.post("/links")
def api_cmp_create_link(
    payload: CreateLinkPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        svc = CrossComparatorService(ctx)
        created = svc.create_link(payload.model_dump())
        return {"ok": True, "link": created, "links": svc.list_links()}
    except Exception as exc:
        return json_error(str(exc), 400)


@router.put("/links/{link_id}")
def api_cmp_update_link(
    link_id: str,
    payload: UpdateLinkPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        svc = CrossComparatorService(ctx)
        body = {k: v for k, v in payload.model_dump().items() if v is not None}
        updated = svc.update_link(link_id, body)
        return {"ok": True, "link": updated, "links": svc.list_links()}
    except KeyError as exc:
        return json_error(str(exc), 404)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/links/{link_id}/activate")
def api_cmp_activate_link(
    link_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        svc = CrossComparatorService(ctx)
        active = svc.activate_link(link_id)
        return {
            "ok": True,
            "active_link": active,
            "pairs": svc.list_link_pairs(link_id),
        }
    except KeyError as exc:
        return json_error(str(exc), 404)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.delete("/links/{link_id}")
def api_cmp_delete_link(
    link_id: str,
    delete_pairs: bool = Query(default=False),
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        svc = CrossComparatorService(ctx)
        res = svc.delete_link(link_id, delete_pairs=delete_pairs)
        res["links"] = svc.list_links()
        return res
    except KeyError as exc:
        return json_error(str(exc), 404)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.get("/links/{link_id}/pairs")
def api_cmp_list_link_pairs(
    link_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
):
    svc = CrossComparatorService(ctx)
    return {"ok": True, "link_id": link_id, "pairs": svc.list_link_pairs(link_id)}


@router.post("/links/{link_id}/pairs/suggest")
def api_cmp_suggest_pairs(
    link_id: str,
    payload: SuggestPairsPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        return CrossComparatorService(ctx).suggest_same_name_pairs(
            link_id,
            source_schema=payload.source_schema,
            target_schema=payload.target_schema,
            min_similarity=payload.min_similarity,
            limit=payload.limit,
            top_k=payload.top_k,
        )
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/links/{link_id}/pairs/batch")
def api_cmp_batch_create_pairs(
    link_id: str,
    payload: BatchCreatePairsPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        return CrossComparatorService(ctx).batch_create_table_pairs(link_id, payload.pairs)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.get("/pairs/unassigned")
def api_cmp_list_unassigned_pairs(
    ctx: PlatformContext = Depends(get_platform_context),
):
    svc = CrossComparatorService(ctx)
    items = svc.list_unassigned_pairs()
    return {
        "ok": True,
        "count": len(items),
        "pairs": items,
        "links": svc.list_links(),
    }


@router.post("/pairs/batch-move")
def api_cmp_batch_move_pairs(
    payload: BatchMovePairsPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        return CrossComparatorService(ctx).batch_move_table_pairs(
            payload.table_keys,
            target_link_id=payload.target_link_id,
            source_connection_id=payload.source_connection_id,
            target_connection_id=payload.target_connection_id,
        )
    except KeyError as exc:
        return json_error(str(exc), 404)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/pairs/auto-assign")
def api_cmp_auto_assign_pairs(
    payload: Optional[AutoAssignPairsPayload] = None,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        keys = payload.table_keys if payload else None
        return CrossComparatorService(ctx).auto_assign_unassigned_pairs(table_keys=keys)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/pairs/batch-delete")
def api_cmp_batch_delete_pairs(
    payload: BatchDeletePairsPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        return CrossComparatorService(ctx).batch_delete_table_pairs(payload.table_keys)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/pairs/auto-match")
def api_cmp_auto_match_columns(
    payload: AutoMatchColumnsPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        svc = CrossComparatorService(ctx)
        res = svc.suggest_column_pairs(
            payload.source_columns,
            payload.target_columns,
            existing_pairs=payload.existing_pairs,
            src_std_map=payload.source_std_map,
            tgt_std_map=payload.target_std_map,
            min_similarity=payload.min_similarity,
            top_k=payload.top_k,
        )
        return {
            "ok": True,
            "pairings": res["pairings"],
            "suggestions": res["suggestions"],
            "matched_count": len(res["suggestions"]),
            "filtered_out_count": res["filtered_out_count"],
            "min_similarity": res["min_similarity"],
            "summary": res["summary"],
        }
    except Exception as exc:
        return json_error(str(exc), 400)


@router.put("/pairs/{table_key:path}/config")
def api_cmp_update_pair_config(
    table_key: str,
    payload: UpdateTablePairConfigPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        body = {k: v for k, v in payload.model_dump().items() if v is not None}
        return CrossComparatorService(ctx).update_table_pair_config(table_key, body)
    except KeyError as exc:
        return json_error(str(exc), 404)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.delete("/pairs/{table_key:path}")
def api_cmp_delete_pair(
    table_key: str,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        return CrossComparatorService(ctx).delete_table_pair(table_key)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.get("/whitelist/presets")
def api_cmp_whitelist_presets(
    ctx: PlatformContext = Depends(get_platform_context),
):
    _ = ctx
    return {"ok": True, "presets": list_whitelist_presets()}


@router.post("/filters/extract-params")
def api_cmp_extract_filter_params(
    payload: ExtractFilterParamsPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    _ = ctx
    return {"ok": True, "params": extract_filter_params(payload.filters)}


# =============================================================================
# v5.0.0 全量数据一致性核对引擎（单表 & 批量 + SSE 进度流 + Excel/HTML 回执）
# =============================================================================


@router.post("/reconcile/runs")
def api_cmp_start_reconcile_run(
    payload: StartReconcileRunPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        svc = CrossComparatorService(ctx)
        engine = DataReconcileEngine(ctx, svc)
        return engine.start_run(payload.model_dump(), sync=False)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.get("/reconcile/runs")
def api_cmp_list_reconcile_runs(
    link_id: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
    ctx: PlatformContext = Depends(get_platform_context),
):
    svc = CrossComparatorService(ctx)
    return {"ok": True, "runs": svc.list_reconcile_runs(link_id=link_id, limit=limit)}


@router.get("/reconcile/runs/{run_id}")
def api_cmp_get_reconcile_run(
    run_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
):
    svc = CrossComparatorService(ctx)
    rec = svc.get_reconcile_run(run_id, include_items=True)
    if not rec:
        return json_error("未找到指定的核对回执", 404)
    return {"ok": True, "run": rec}


@router.get("/reconcile/runs/{run_id}/stream")
async def api_cmp_stream_reconcile_run(
    run_id: str,
    request: Request,
    ctx: PlatformContext = Depends(get_platform_context),
):
    svc = CrossComparatorService(ctx)
    hub = get_reconcile_hub(ctx)
    run_rec = svc.get_reconcile_run(run_id, include_items=True)
    if not run_rec:
        return json_error("未找到指定的核对任务", 404)

    async def _gen():
        init_payload = json.dumps({"type": "snapshot", "run": run_rec}, ensure_ascii=False)
        yield f"data: {init_payload}\n\n"
        if run_rec.get("status") != "running" and not hub.is_running(run_id):
            return
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[Optional[dict]] = asyncio.Queue(maxsize=256)
        hub.subscribe(run_id, loop, q)
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=10.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    if not hub.is_running(run_id):
                        latest = svc.get_reconcile_run(run_id, include_items=True)
                        if latest and latest.get("status") != "running":
                            yield f"data: {json.dumps({'type': 'run_completed', 'run': latest}, ensure_ascii=False)}\n\n"
                            break
                    continue
                if ev is None:
                    break
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                if ev.get("type") in ("run_completed", "run_cancelled", "run_failed"):
                    break
        finally:
            hub.unsubscribe(run_id, loop, q)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/reconcile/runs/{run_id}/cancel")
def api_cmp_cancel_reconcile_run(
    run_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        svc = CrossComparatorService(ctx)
        return DataReconcileEngine(ctx, svc).cancel_run(run_id)
    except KeyError as exc:
        return json_error(str(exc), 404)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.delete("/reconcile/runs/{run_id}")
def api_cmp_delete_reconcile_run(
    run_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
):
    return CrossComparatorService(ctx).delete_reconcile_run(run_id)


@router.get("/reconcile/runs/{run_id}/export.xlsx")
def api_cmp_export_reconcile_xlsx(
    run_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
):
    run = CrossComparatorService(ctx).get_reconcile_run(run_id, include_items=True)
    if not run:
        return json_error("未找到指定的核对回执", 404)
    raw = build_reconcile_receipt_xlsx_bytes(run)
    code = str(run.get("batch_code") or run_id)
    return file_download_response(
        raw,
        f"DataOG_数据核对回执_{code}.xlsx",
        media_type=MEDIA_TYPE_XLSX,
        ascii_fallback=f"reconcile_{code}.xlsx",
    )


@router.get("/reconcile/runs/{run_id}/export.html")
def api_cmp_export_reconcile_html(
    run_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
):
    run = CrossComparatorService(ctx).get_reconcile_run(run_id, include_items=True)
    if not run:
        return json_error("未找到指定的核对回执", 404)
    raw = build_reconcile_receipt_html_bytes(run)
    code = str(run.get("batch_code") or run_id)
    return file_download_response(
        raw,
        f"DataOG_数据核对离线回执_{code}.html",
        media_type=MEDIA_TYPE_HTML,
        ascii_fallback=f"reconcile_{code}.html",
    )


# =============================================================================
# v5.0.0 阶段二：存储过程 / SQL 代码血缘解析与可控多轮追问 API
# =============================================================================


@router.get("/lineage/sessions")
def api_cmp_list_lineage_sessions(
    link_id: str = Query(default=""),
    limit: int = Query(default=30, ge=1, le=100),
    ctx: PlatformContext = Depends(get_platform_context),
):
    svc = CrossComparatorService(ctx)
    return {"ok": True, "sessions": svc.list_lineage_sessions(link_id=link_id, limit=limit)}


@router.post("/lineage/sessions")
async def api_cmp_create_lineage_session(
    payload: CreateLineageSessionPayload,
    request: Request,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    svc = CrossComparatorService(ctx)
    lin = LineageAnalyzerService(ctx, svc)
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="AI 血缘解析",
        start_detail="正在结合静态预解析与大模型剖析存储过程字段血缘...",
        fn=lambda progress_cb=None: {"ok": True, "session": lin.create_session(payload.model_dump())},
        finish_stage="解析完成",
        default_detail="血缘解析完成",
    )


@router.get("/lineage/sessions/{session_id}")
def api_cmp_get_lineage_session(
    session_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
):
    svc = CrossComparatorService(ctx)
    lin = LineageAnalyzerService(ctx, svc)
    sess = svc.get_lineage_session(session_id)
    if not sess:
        return json_error("未找到指定的血缘解析会话", 404)
    return {"ok": True, "session": lin._enrich_session_with_metadata(sess)}


@router.post("/lineage/sessions/{session_id}/supply")
async def api_cmp_supply_lineage_script(
    session_id: str,
    payload: SupplyUpstreamScriptPayload,
    request: Request,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    svc = CrossComparatorService(ctx)
    lin = LineageAnalyzerService(ctx, svc)
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="拼接上游血缘",
        start_detail="正在将补充存储过程与已有血缘做跨层穿透拼接...",
        fn=lambda progress_cb=None: {
            "ok": True,
            "session": lin.supply_upstream_script(session_id, payload.model_dump()),
        },
        finish_stage="拼接完成",
        default_detail="上游血缘穿透更新完成",
    )


@router.post("/lineage/sessions/{session_id}/terminal")
def api_cmp_mark_lineage_terminal(
    session_id: str,
    payload: MarkTerminalTablePayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        svc = CrossComparatorService(ctx)
        lin = LineageAnalyzerService(ctx, svc)
        return {"ok": True, "session": lin.mark_upstream_terminal(session_id, payload.table_ref)}
    except KeyError as exc:
        return json_error(str(exc), 404)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/lineage/sessions/{session_id}/followup")
async def api_cmp_lineage_followup(
    session_id: str,
    payload: LineageFollowupPayload,
    request: Request,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    svc = CrossComparatorService(ctx)
    lin = LineageAnalyzerService(ctx, svc)
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="修正字段血缘",
        start_detail="正在根据补充指令更新字段血缘映射...",
        fn=lambda progress_cb=None: {
            "ok": True,
            "session": lin.followup_instruction(session_id, payload.model_dump()),
        },
        finish_stage="更新完成",
        default_detail="字段血缘已更新",
    )


@router.post("/lineage/sessions/{session_id}/commit")
def api_cmp_commit_lineage_session(
    session_id: str,
    payload: CommitLineageSessionPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        svc = CrossComparatorService(ctx)
        lin = LineageAnalyzerService(ctx, svc)
        return lin.commit_session_to_link(session_id, payload.model_dump())
    except KeyError as exc:
        return json_error(str(exc), 404)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.delete("/lineage/sessions/{session_id}")
def api_cmp_delete_lineage_session(
    session_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
):
    return CrossComparatorService(ctx).delete_lineage_session(session_id)
