"""AI 只读智能数据探查模块路由 (/api/modules/data_explorer).

严格遵循插件隔离铁律：仅依赖 `core.platform` 底座，与其他 `modules/*` 零私有互引。
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from core.platform.context import PlatformContext, get_platform_context
from core.platform.http_utils import extract_task_id, json_error, run_tracked_task
from modules.data_explorer.data_editor_service import (
    DataEditorService,
    RowMatchConflictError,
    VerificationCodeError,
)
from modules.data_explorer.partition_service import PartitionInspectorService
from modules.data_explorer.schemas import (
    AskExplorerPayload,
    BrowseTablePayload,
    CommitDataEditsPayload,
    CreateExplorerSessionPayload,
    EditableSqlQueryPayload,
    InspectPartitionPayload,
    IssueVerifyCodePayload,
    PreviewDataEditsPayload,
    ProfileColumnDistributionPayload,
    RollbackEditBatchPayload,
    ScanSchemaPartitionsPayload,
    UpdateExplorerSessionPayload,
)
from modules.data_explorer.service import DataExplorerService

router = APIRouter(prefix="/api/modules/data_explorer", tags=["data_explorer"])


@router.get("/sessions")
def api_list_explorer_sessions(
    connection_id: Optional[str] = Query(default=None),
    limit: int = Query(default=60, ge=1, le=200),
    ctx: PlatformContext = Depends(get_platform_context),
):
    svc = DataExplorerService(ctx)
    return {
        "ok": True,
        "sessions": svc.list_sessions(connection_id=connection_id, limit=limit),
        "llm_models": ctx.llm_hub.list_available_models(),
    }


@router.post("/sessions")
def api_create_explorer_session(
    payload: CreateExplorerSessionPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    svc = DataExplorerService(ctx)
    try:
        created = svc.create_session(
            connection_id=payload.connection_id,
            schema_name=payload.schema_name,
            focus_tables=payload.focus_tables,
            title=payload.title,
            provider_id=payload.provider_id,
            model=payload.model,
        )
        return {
            "ok": True,
            "session": created,
            "sessions": svc.list_sessions(connection_id=payload.connection_id),
        }
    except Exception as exc:
        return json_error(str(exc), 400)


@router.get("/sessions/{session_id}")
def api_get_explorer_session(
    session_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
):
    detail = DataExplorerService(ctx).get_session_detail(session_id)
    if detail is None:
        return json_error("未找到指定的探查会话", 404)
    return {"ok": True, "session": detail}


@router.patch("/sessions/{session_id}")
@router.put("/sessions/{session_id}")
def api_update_explorer_session(
    session_id: str,
    payload: UpdateExplorerSessionPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    updated = DataExplorerService(ctx).update_session(
        session_id,
        title=payload.title,
        schema_name=payload.schema_name,
        focus_tables=payload.focus_tables,
    )
    if updated is None:
        return json_error("未找到指定的探查会话", 404)
    return {"ok": True, "session": updated}


@router.delete("/sessions/{session_id}")
def api_delete_explorer_session(
    session_id: str,
    connection_id: Optional[str] = Query(default=None),
    ctx: PlatformContext = Depends(get_platform_context),
):
    svc = DataExplorerService(ctx)
    if not svc.delete_session(session_id):
        return json_error("未找到要删除的探查会话", 404)
    return {
        "ok": True,
        "sessions": svc.list_sessions(connection_id=connection_id),
        "message": "探查会话已删除",
    }


@router.post("/explore")
async def api_run_ai_exploration(
    payload: AskExplorerPayload,
    request: Request,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="AI 只读智能探查",
        start_detail="正在校验数据源连接与探查沙箱环境...",
        fn=DataExplorerService(ctx).ask_and_explore,
        kwargs={
            "session_id": payload.session_id,
            "connection_id": payload.connection_id,
            "schema_name": payload.schema_name,
            "focus_tables": payload.focus_tables,
            "prompt": payload.prompt,
            "goal_type": payload.goal_type,
            "provider_id": payload.provider_id,
            "model": payload.model,
            "max_steps": payload.max_steps,
            "sample_limit": payload.sample_limit,
        },
        inject_cancel_check=True,
        finish_stage="探查完成",
        detail_fn=lambda r: (
            f"已完成 AI 只读探查（共 {len(((r.get('assistant_message') or {}).get('steps') or []))} 步采样）"
        ),
        count_fn=lambda r: (
            len(((r.get("assistant_message") or {}).get("steps") or [])),
            len(((r.get("assistant_message") or {}).get("steps") or [])),
        ),
        response_fn=lambda r: {"ok": True, **r},
    )


# =========================================================================
# 在线数据编辑、分页筛选、验证码二次确认与变更审计回滚 (/editor/*)
# =========================================================================


@router.post("/editor/browse")
async def api_editor_browse_table(
    payload: BrowseTablePayload,
    request: Request,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    target_label = (
        f"{payload.schema_name}.{payload.table_name}"
        if payload.schema_name
        else payload.table_name
    )
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title=f"加载表数据 {target_label}",
        start_detail=f"正在读取第 {payload.page} 页数据（每页 {payload.page_size} 行）...",
        fn=DataEditorService(ctx).browse_table,
        kwargs={
            "connection_id": payload.connection_id,
            "schema_name": payload.schema_name,
            "table_name": payload.table_name,
            "where_clause": payload.where_clause,
            "order_by": payload.order_by,
            "page": payload.page,
            "page_size": payload.page_size,
            "custom_key_columns": payload.custom_key_columns or None,
        },
        finish_stage="数据加载完成",
        detail_fn=lambda r: str((r.get("result") or {}).get("message") or f"已加载 {target_label}"),
        count_fn=lambda r: (
            int((r.get("result") or {}).get("row_count") or 0),
            int((r.get("result") or {}).get("row_count") or 0),
        ),
        response_fn=lambda r: {"ok": True, **r},
    )


@router.post("/editor/query")
async def api_editor_execute_sql(
    payload: EditableSqlQueryPayload,
    request: Request,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="执行 SQL 查询",
        start_detail=f"正在解析查询与定位键策略（上限 {payload.limit} 行）...",
        fn=DataEditorService(ctx).execute_editable_sql,
        kwargs={
            "connection_id": payload.connection_id,
            "sql": payload.sql,
            "limit": payload.limit,
            "timeout_sec": payload.timeout_sec,
            "custom_key_columns": payload.custom_key_columns or None,
        },
        finish_stage="查询完成",
        detail_fn=lambda r: str((r.get("result") or {}).get("message") or "查询完成"),
        count_fn=lambda r: (
            int((r.get("result") or {}).get("row_count") or 0),
            int((r.get("result") or {}).get("row_count") or 0),
        ),
        response_fn=lambda r: {"ok": True, **r},
    )


@router.post("/editor/preview-changes")
def api_editor_preview_changes(
    payload: PreviewDataEditsPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        plan = DataEditorService(ctx).preview_changes(
            connection_id=payload.connection_id,
            schema_name=payload.schema_name,
            table_name=payload.table_name,
            locator_tier=payload.locator_tier,
            locator_columns=payload.locator_columns,
            operations=[op.model_dump() for op in payload.operations],
        )
        return {"ok": True, "preview": plan}
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/editor/challenge")
def api_editor_issue_challenge(
    payload: IssueVerifyCodePayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        chal = DataEditorService(ctx).issue_confirm_challenge(
            action_kind=payload.action_kind,
            connection_id=payload.connection_id,
            schema_name=payload.schema_name,
            table_name=payload.table_name,
            batch_id=payload.batch_id,
        )
        return {"ok": True, **chal}
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/editor/commit")
async def api_editor_commit_changes(
    payload: CommitDataEditsPayload,
    request: Request,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    tid = extract_task_id(request, task_id)
    try:
        if tid:
            ctx.task_progress.start(
                tid,
                "提交数据修改",
                detail=f"正在校验并原子提交 {len(payload.operations)} 条行变更...",
            )
        reporter = ctx.task_progress.make_reporter(tid)
        res = await run_in_threadpool(
            DataEditorService(ctx).commit_changes,
            connection_id=payload.connection_id,
            schema_name=payload.schema_name,
            table_name=payload.table_name,
            locator_tier=payload.locator_tier,
            locator_columns=payload.locator_columns,
            operations=[op.model_dump() for op in payload.operations],
            challenge_id=payload.challenge_id,
            verification_code=payload.verification_code,
            note=payload.note,
            progress_cb=reporter,
        )
        if tid and not ctx.task_progress.is_cancelled(tid):
            ctx.task_progress.finish(
                tid,
                stage="提交完成",
                detail=res.get("message") or "数据修改已提交",
                processed=len(payload.operations),
                total=len(payload.operations),
            )
        return {"ok": True, **res}
    except VerificationCodeError as vex:
        if tid and not ctx.task_progress.is_cancelled(tid):
            ctx.task_progress.fail(tid, str(vex))
        return JSONResponse(
            {"ok": False, "error": str(vex), "error_code": "INVALID_VERIFICATION_CODE"},
            status_code=400,
        )
    except RowMatchConflictError as cex:
        if tid and not ctx.task_progress.is_cancelled(tid):
            ctx.task_progress.fail(tid, str(cex))
        return JSONResponse(
            {
                "ok": False,
                "error": str(cex),
                "error_code": "ROW_MATCH_CONFLICT",
                "failed_row_ref": cex.row_ref,
                "failed_item_index": cex.item_index,
                "matched_rows": cex.matched_rows,
            },
            status_code=409,
        )
    except Exception as exc:
        if tid and not ctx.task_progress.is_cancelled(tid):
            ctx.task_progress.fail(tid, str(exc))
        return json_error(str(exc), 400)


# =========================================================================
# 跨库分区表透视、数据分布与倾斜诊断 (/partitions/*)
# =========================================================================


@router.post("/partitions/inspect")
async def api_inspect_table_partitions(
    payload: InspectPartitionPayload,
    request: Request,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    target_label = (
        f"{payload.schema_name}.{payload.table_name}"
        if payload.schema_name
        else payload.table_name
    )
    mode_tag = "精确统计" if str(payload.mode).lower() == "exact" else "分区透视"
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title=f"{mode_tag} {target_label}",
        start_detail=f"正在探查 {target_label} 的分区定义与数据分布...",
        fn=PartitionInspectorService(ctx).inspect_table,
        kwargs={
            "connection_id": payload.connection_id,
            "schema_name": payload.schema_name,
            "table_name": payload.table_name,
            "mode": payload.mode,
            "timeout_sec": payload.timeout_sec,
            "exact_max_partitions": payload.exact_max_partitions,
        },
        inject_cancel_check=True,
        finish_stage="透视完成",
        detail_fn=lambda r: (
            f"已完成 {target_label} 分析（{int((r.get('summary') or {}).get('partition_count') or 0)} 个分区）"
        ),
        count_fn=lambda r: (
            int((r.get("summary") or {}).get("partition_count") or 0),
            int((r.get("summary") or {}).get("partition_count") or 0),
        ),
        response_fn=lambda r: {"ok": True, "report": r},
    )


@router.post("/partitions/profile-column")
async def api_profile_column_distribution(
    payload: ProfileColumnDistributionPayload,
    request: Request,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    target_label = f"{payload.table_name}.{payload.column_name}"
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title=f"字段倾斜分析 {target_label}",
        start_detail=f"正在统计 {target_label} 的基数与 Top {payload.top_n} 分布...",
        fn=PartitionInspectorService(ctx).profile_column_distribution,
        kwargs={
            "connection_id": payload.connection_id,
            "schema_name": payload.schema_name,
            "table_name": payload.table_name,
            "column_name": payload.column_name,
            "where_clause": payload.where_clause,
            "top_n": payload.top_n,
            "timeout_sec": payload.timeout_sec,
        },
        inject_cancel_check=True,
        finish_stage="分析完成",
        detail_fn=lambda r: f"已统计 {target_label} 分布（基数 {int(r.get('distinct_count') or 0)}）",
        count_fn=lambda r: (len(r.get("buckets") or []), len(r.get("buckets") or [])),
        response_fn=lambda r: {"ok": True, "profile": r},
    )


@router.post("/partitions/scan-schema")
async def api_scan_schema_partitions(
    payload: ScanSchemaPartitionsPayload,
    request: Request,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="扫描分区表目录",
        start_detail=f"正在扫描 Schema {payload.schema_name or '(默认)'} 下的分区表...",
        fn=PartitionInspectorService(ctx).scan_schema_partitions,
        kwargs={
            "connection_id": payload.connection_id,
            "schema_name": payload.schema_name,
            "limit": payload.limit,
        },
        inject_cancel_check=True,
        finish_stage="扫描完成",
        detail_fn=lambda r: f"已发现 {int(r.get('total') or 0)} 张分区表",
        count_fn=lambda r: (int(r.get("total") or 0), int(r.get("total") or 0)),
        response_fn=lambda r: {"ok": True, **r},
    )


@router.get("/editor/logs")
def api_editor_list_logs(
    connection_id: Optional[str] = Query(default=None),
    schema_name: Optional[str] = Query(default=None),
    table_name: Optional[str] = Query(default=None),
    limit: int = Query(default=80, ge=1, le=300),
    ctx: PlatformContext = Depends(get_platform_context),
):
    batches = DataEditorService(ctx).list_edit_batches(
        connection_id=connection_id,
        schema_name=schema_name,
        table_name=table_name,
        limit=limit,
    )
    return {"ok": True, "batches": batches}


@router.get("/editor/logs/{batch_id}")
def api_editor_get_log_detail(
    batch_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
):
    detail = DataEditorService(ctx).get_edit_batch_detail(batch_id)
    if detail is None:
        return json_error("未找到指定的数据变更日志批次", 404)
    return {"ok": True, "batch": detail}


@router.post("/editor/logs/{batch_id}/rollback")
async def api_editor_rollback_log(
    batch_id: str,
    payload: RollbackEditBatchPayload,
    request: Request,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    tid = extract_task_id(request, task_id)
    try:
        if tid:
            ctx.task_progress.start(
                tid,
                "回滚数据变更",
                detail=f"正在校验验证码并准备逆序回滚批次 {batch_id}...",
            )
        reporter = ctx.task_progress.make_reporter(tid)
        res = await run_in_threadpool(
            DataEditorService(ctx).rollback_edit_batch,
            batch_id=batch_id,
            challenge_id=payload.challenge_id,
            verification_code=payload.verification_code,
            note=payload.note,
            progress_cb=reporter,
        )
        if tid and not ctx.task_progress.is_cancelled(tid):
            ctx.task_progress.finish(
                tid,
                stage="回滚完成",
                detail=res.get("message") or "数据回滚已完成",
            )
        return {"ok": True, **res}
    except LookupError as lex:
        if tid and not ctx.task_progress.is_cancelled(tid):
            ctx.task_progress.fail(tid, str(lex))
        return json_error(str(lex), 404)
    except VerificationCodeError as vex:
        if tid and not ctx.task_progress.is_cancelled(tid):
            ctx.task_progress.fail(tid, str(vex))
        return JSONResponse(
            {"ok": False, "error": str(vex), "error_code": "INVALID_VERIFICATION_CODE"},
            status_code=400,
        )
    except RowMatchConflictError as cex:
        if tid and not ctx.task_progress.is_cancelled(tid):
            ctx.task_progress.fail(tid, str(cex))
        return JSONResponse(
            {
                "ok": False,
                "error": str(cex),
                "error_code": "ROW_MATCH_CONFLICT",
                "failed_row_ref": cex.row_ref,
                "failed_item_index": cex.item_index,
                "matched_rows": cex.matched_rows,
            },
            status_code=409,
        )
    except Exception as exc:
        if tid and not ctx.task_progress.is_cancelled(tid):
            ctx.task_progress.fail(tid, str(exc))
        return json_error(str(exc), 400)


# =========================================================================
# 跨库分区表透视、数据分布与倾斜诊断 (/partitions/*)
# =========================================================================


@router.post("/partitions/inspect")
async def api_inspect_table_partitions(
    payload: InspectPartitionPayload,
    request: Request,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    target_label = (
        f"{payload.schema_name}.{payload.table_name}"
        if payload.schema_name
        else payload.table_name
    )
    mode_tag = "精确统计" if str(payload.mode).lower() == "exact" else "分区透视"
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title=f"{mode_tag} {target_label}",
        start_detail=f"正在探查 {target_label} 的分区定义与数据分布...",
        fn=PartitionInspectorService(ctx).inspect_table,
        kwargs={
            "connection_id": payload.connection_id,
            "schema_name": payload.schema_name,
            "table_name": payload.table_name,
            "mode": payload.mode,
            "timeout_sec": payload.timeout_sec,
            "exact_max_partitions": payload.exact_max_partitions,
        },
        inject_cancel_check=True,
        finish_stage="透视完成",
        detail_fn=lambda r: (
            f"已完成 {target_label} 分析（{int((r.get('summary') or {}).get('partition_count') or 0)} 个分区）"
        ),
        count_fn=lambda r: (
            int((r.get("summary") or {}).get("partition_count") or 0),
            int((r.get("summary") or {}).get("partition_count") or 0),
        ),
        response_fn=lambda r: {"ok": True, "report": r},
    )


@router.post("/partitions/profile-column")
async def api_profile_column_distribution(
    payload: ProfileColumnDistributionPayload,
    request: Request,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    target_label = f"{payload.table_name}.{payload.column_name}"
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title=f"字段倾斜分析 {target_label}",
        start_detail=f"正在统计 {target_label} 的基数与 Top {payload.top_n} 分布...",
        fn=PartitionInspectorService(ctx).profile_column_distribution,
        kwargs={
            "connection_id": payload.connection_id,
            "schema_name": payload.schema_name,
            "table_name": payload.table_name,
            "column_name": payload.column_name,
            "where_clause": payload.where_clause,
            "top_n": payload.top_n,
            "timeout_sec": payload.timeout_sec,
        },
        inject_cancel_check=True,
        finish_stage="分析完成",
        detail_fn=lambda r: f"已统计 {target_label} 分布（基数 {int(r.get('distinct_count') or 0)}）",
        count_fn=lambda r: (len(r.get("buckets") or []), len(r.get("buckets") or [])),
        response_fn=lambda r: {"ok": True, "profile": r},
    )


@router.post("/partitions/scan-schema")
async def api_scan_schema_partitions(
    payload: ScanSchemaPartitionsPayload,
    request: Request,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="扫描分区表目录",
        start_detail=f"正在扫描 Schema {payload.schema_name or '(默认)'} 下的分区表...",
        fn=PartitionInspectorService(ctx).scan_schema_partitions,
        kwargs={
            "connection_id": payload.connection_id,
            "schema_name": payload.schema_name,
            "limit": payload.limit,
        },
        inject_cancel_check=True,
        finish_stage="扫描完成",
        detail_fn=lambda r: f"已发现 {int(r.get('total') or 0)} 张分区表",
        count_fn=lambda r: (int(r.get("total") or 0), int(r.get("total") or 0)),
        response_fn=lambda r: {"ok": True, **r},
    )
