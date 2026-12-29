"""便利工具箱 FastAPI 路由层 (router.py).

严格遵循 Gate 2 强契约：
- 所有端点必须注入 `ctx: PlatformContext = Depends(get_platform_context)`；
- 所有端点参数与返回值声明完整类型注解，确保 `typing.get_type_hints(fn, include_extras=True)` 零报错；
- 审计账本严格不可删改，不提供任何 DELETE/PUT 审计记录接口。
"""

from __future__ import annotations

from typing import Any, Callable, Dict

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from core.platform.context import PlatformContext, get_platform_context
from core.platform.http_utils import extract_task_id, file_download_response, json_error, run_tracked_task

from .db_session import TableLockConflictError
from .schemas import (
    AIParamAssistPayload,
    AIPlanAnalyzePayload,
    AIRunDiagnosePayload,
    CopyDateRequestPayload,
    DateColumnSuggestPayload,
    DdlBackupCleanupPayload,
    DdlBackupListPayload,
    DdlSnapshotImportPayload,
    DdlSyncRequestPayload,
    KillLockRequestPayload,
    PresetSavePayload,
)
from .service import ToolkitService

router = APIRouter(prefix="/api/modules/toolkit", tags=["toolkit"])

_LOCK_CONFLICT_SENTINEL = "_toolkit_table_lock_conflict"


def _build_lock_conflict_sentinel(exc: TableLockConflictError) -> Dict[str, Any]:
    locked = dict(getattr(exc, "locked_tables", None) or {})
    conflict_run_ids = list(getattr(exc, "conflict_run_ids", None) or sorted(set(locked.values())))
    return {
        _LOCK_CONFLICT_SENTINEL: True,
        "ok": False,
        "error": str(exc),
        "code": "TABLE_LOCK_CONFLICT",
        "locked_tables": locked,
        "conflict_run_ids": conflict_run_ids,
    }


def _make_lock_conflict_response_fn(ctx: PlatformContext, tid: str) -> Callable[[Any], Any]:
    def _response(res: Any) -> Any:
        if isinstance(res, dict) and res.get(_LOCK_CONFLICT_SENTINEL):
            payload = {k: v for k, v in res.items() if k != _LOCK_CONFLICT_SENTINEL}
            if tid:
                try:
                    ctx.task_progress.fail(tid, str(payload.get("error") or "目标表正在执行其他任务"))
                except Exception:
                    pass
            return JSONResponse(payload, status_code=409)
        return res

    return _response


@router.get("/overview")
def api_overview(ctx: PlatformContext = Depends(get_platform_context)) -> Dict[str, Any]:
    return ToolkitService(ctx).get_overview()


@router.get("/tools")
def api_list_tools(ctx: PlatformContext = Depends(get_platform_context)) -> Dict[str, Any]:
    return {"ok": True, "tools": ToolkitService(ctx).list_tools()}


@router.post("/tools/copy-date/suggest-columns")
def api_suggest_date_columns(
    payload: DateColumnSuggestPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return ToolkitService(ctx).suggest_date_columns(payload.connection_id, payload.tables)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/tools/copy-date/plan")
async def api_copy_date_plan(
    request: Request,
    payload: CopyDateRequestPayload,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    svc = ToolkitService(ctx)
    params = payload.model_dump()
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="批量日期复制 · 预检评估",
        start_detail="正在连接目标库并探测物理表、日期格式与分区安全边界...",
        fn=svc.plan_copy_date,
        args=(params,),
        inject_progress_cb=True,
        inject_cancel_check=True,
        count_fn=lambda r: (
            int((r.get("summary") or {}).get("matched") or 0),
            int((r.get("summary") or {}).get("matched") or 0),
        ),
        detail_fn=lambda r: (
            f"命中 {(r.get('summary') or {}).get('matched', 0)} 表"
            f"（可执行 {(r.get('summary') or {}).get('executable', 0)} / 阻断 {(r.get('summary') or {}).get('blocked', 0)}）"
        ),
    )


@router.post("/tools/copy-date/execute")
async def api_copy_date_execute(
    request: Request,
    payload: CopyDateRequestPayload,
    task_id: str = Query(default=""),
    async_mode: bool = Query(default=False),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    svc = ToolkitService(ctx)
    params = payload.model_dump()
    eff_tid = extract_task_id(request, task_id)

    if async_mode:
        try:
            accepted = await run_in_threadpool(svc.submit_copy_date_async, params, eff_tid)
            return JSONResponse(status_code=202, content=accepted)
        except TableLockConflictError as exc:
            conflict_payload = {
                k: v for k, v in _build_lock_conflict_sentinel(exc).items() if k != _LOCK_CONFLICT_SENTINEL
            }
            return JSONResponse(conflict_payload, status_code=409)
        except Exception as exc:
            return json_error(str(exc), 400)

    def _run_exec(
        p: Dict[str, Any],
        *,
        progress_cb: Any = None,
        cancel_check: Any = None,
    ) -> Dict[str, Any]:
        try:
            return svc.execute_copy_date(
                p,
                task_id=eff_tid,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
            )
        except TableLockConflictError as exc:
            return _build_lock_conflict_sentinel(exc)

    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="批量日期复制 · 执行引擎",
        start_detail="正在加锁初始化并创建不可变审计批次...",
        fn=_run_exec,
        args=(params,),
        inject_progress_cb=True,
        inject_cancel_check=True,
        count_fn=lambda r: (
            int((r.get("summary") or {}).get("succeeded_tables") or 0),
            int((r.get("summary") or {}).get("matched_tables") or 0),
        ),
        detail_fn=lambda r: str(r.get("message") or r.get("error") or "执行完成"),
        warning_fn=lambda r: str(r.get("warning") or ""),
        response_fn=_make_lock_conflict_response_fn(ctx, eff_tid),
    )


@router.get("/tools/copy-date/progress/{task_id}")
def api_copy_date_progress(
    task_id: str,
    run_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Dict[str, Any]:
    return ToolkitService(ctx).get_copy_date_progress(task_id, run_id=run_id)


@router.post("/tools/kill-lock/scan")
async def api_kill_lock_scan(
    request: Request,
    payload: KillLockRequestPayload,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    svc = ToolkitService(ctx)
    params = payload.model_dump()
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="表锁清场 · 会话扫描",
        start_detail="正在读取集群真实表锁与活跃会话视图...",
        fn=svc.scan_kill_lock,
        args=(params,),
        inject_progress_cb=True,
        inject_cancel_check=True,
        count_fn=lambda r: (
            int((r.get("summary") or {}).get("matched") or 0),
            max(1, int((r.get("summary") or {}).get("matched") or 0)),
        ),
        detail_fn=lambda r: (
            f"命中 {(r.get('summary') or {}).get('matched', 0)} 个会话"
            f"（真实持锁 {(r.get('summary') or {}).get('holding_lock', 0)} 个）"
        ),
    )


@router.post("/tools/kill-lock/execute")
async def api_kill_lock_execute(
    request: Request,
    payload: KillLockRequestPayload,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    svc = ToolkitService(ctx)
    params = payload.model_dump()
    eff_tid = extract_task_id(request, task_id)

    def _run_kill(
        p: Dict[str, Any],
        *,
        progress_cb: Any = None,
        cancel_check: Any = None,
    ) -> Dict[str, Any]:
        try:
            return svc.execute_kill_lock(
                p,
                task_id=eff_tid,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
            )
        except TableLockConflictError as exc:
            return _build_lock_conflict_sentinel(exc)

    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="表锁清场 · 守护执行",
        start_detail="正在初始化清场守护并创建不可变审计批次...",
        fn=_run_kill,
        args=(params,),
        inject_progress_cb=True,
        inject_cancel_check=True,
        count_fn=lambda r: (
            int((r.get("summary") or {}).get("total_killed") or 0),
            max(1, int((r.get("summary") or {}).get("matched_sessions") or 1)),
        ),
        detail_fn=lambda r: str(r.get("message") or r.get("error") or "清场完成"),
        warning_fn=lambda r: str(r.get("warning") or ""),
        response_fn=_make_lock_conflict_response_fn(ctx, eff_tid),
    )


@router.get("/tools/kill-lock/progress/{task_id}")
def api_kill_lock_progress(
    task_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Dict[str, Any]:
    return ToolkitService(ctx).get_kill_lock_progress(task_id)


@router.post("/tools/ddl-sync/plan")
async def api_ddl_sync_plan(
    request: Request,
    payload: DdlSyncRequestPayload,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    svc = ToolkitService(ctx)
    params = payload.model_dump()
    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="表结构同步 · 预检核对",
        start_detail="正在提取源库表结构并评估目标库方言适配与冲突…",
        fn=svc.plan_ddl_sync,
        args=(params,),
        inject_progress_cb=True,
        inject_cancel_check=True,
        count_fn=lambda r: (
            int((r.get("summary") or {}).get("executable") or 0),
            max(1, int((r.get("summary") or {}).get("total") or 1)),
        ),
        detail_fn=lambda r: (
            f"命中 {(r.get('summary') or {}).get('total', 0)} 表"
            f"（新建 {(r.get('summary') or {}).get('create_new', 0)} / 重建 {(r.get('summary') or {}).get('backup_rebuild', 0)}）"
        ),
    )


@router.post("/tools/ddl-sync/execute")
async def api_ddl_sync_execute(
    request: Request,
    payload: DdlSyncRequestPayload,
    task_id: str = Query(default=""),
    async_mode: bool = Query(default=False),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    svc = ToolkitService(ctx)
    params = payload.model_dump()
    eff_tid = extract_task_id(request, task_id)

    if async_mode:
        try:
            accepted = await run_in_threadpool(svc.submit_ddl_sync_async, params, eff_tid)
            return JSONResponse(status_code=202, content=accepted)
        except TableLockConflictError as exc:
            conflict_payload = {
                k: v for k, v in _build_lock_conflict_sentinel(exc).items() if k != _LOCK_CONFLICT_SENTINEL
            }
            return JSONResponse(conflict_payload, status_code=409)
        except Exception as exc:
            return json_error(str(exc), 400)

    def _run_ddl(
        p: Dict[str, Any],
        *,
        progress_cb: Any = None,
        cancel_check: Any = None,
    ) -> Dict[str, Any]:
        try:
            return svc.execute_ddl_sync(
                p,
                task_id=eff_tid,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
            )
        except TableLockConflictError as exc:
            return _build_lock_conflict_sentinel(exc)

    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="表结构同步 · 执行引擎",
        start_detail="正在初始化结构同步任务并创建不可变审计批次…",
        fn=_run_ddl,
        args=(params,),
        inject_progress_cb=True,
        inject_cancel_check=True,
        count_fn=lambda r: (
            int((r.get("summary") or {}).get("succeeded_tables") or 0),
            max(1, int((r.get("summary") or {}).get("matched_tables") or 1)),
        ),
        detail_fn=lambda r: str(r.get("message") or r.get("error") or "结构同步完成"),
        warning_fn=lambda r: str(r.get("warning") or ""),
        response_fn=_make_lock_conflict_response_fn(ctx, eff_tid),
    )


@router.get("/tools/ddl-sync/progress/{task_id}")
def api_ddl_sync_progress(
    task_id: str,
    run_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Dict[str, Any]:
    return ToolkitService(ctx).get_ddl_sync_progress(task_id, run_id=run_id)


@router.post("/tools/ddl-sync/backups/list")
def api_list_ddl_backups(
    payload: DdlBackupListPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return ToolkitService(ctx).list_ddl_backups(
            connection_id=payload.connection_id,
            run_id=payload.run_id,
            schema_filter=payload.schema_filter,
        )
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/tools/ddl-sync/backups/cleanup")
async def api_cleanup_ddl_backups(
    request: Request,
    payload: DdlBackupCleanupPayload,
    task_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    svc = ToolkitService(ctx)
    params = payload.model_dump()
    eff_tid = extract_task_id(request, task_id)

    def _run_cleanup(
        p: Dict[str, Any],
        *,
        progress_cb: Any = None,
        cancel_check: Any = None,
    ) -> Dict[str, Any]:
        try:
            return svc.cleanup_ddl_backups(
                p,
                task_id=eff_tid,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
            )
        except TableLockConflictError as exc:
            return _build_lock_conflict_sentinel(exc)

    return await run_tracked_task(
        request=request,
        task_id=task_id,
        ctx=ctx,
        title="表结构同步 · 清理备份表",
        start_detail="正在校验备份表白名单并准备安全清理…",
        fn=_run_cleanup,
        args=(params,),
        inject_progress_cb=True,
        inject_cancel_check=True,
        count_fn=lambda r: (
            int((r.get("summary") or {}).get("dropped_count") or 0),
            max(1, int((r.get("summary") or {}).get("matched_tables") or 1)),
        ),
        detail_fn=lambda r: str(r.get("message") or r.get("error") or "备份表清理完成"),
        response_fn=_make_lock_conflict_response_fn(ctx, eff_tid),
    )


@router.get("/tools/ddl-sync/snapshots")
def api_list_ddl_snapshots(
    limit: int = Query(default=50, ge=1, le=200),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Dict[str, Any]:
    return {"ok": True, "items": ToolkitService(ctx).list_ddl_snapshots(limit=limit)}


@router.get("/tools/ddl-sync/snapshots/{snapshot_id}")
def api_get_ddl_snapshot(
    snapshot_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return {"ok": True, "snapshot": ToolkitService(ctx).get_ddl_snapshot(snapshot_id)}
    except Exception as exc:
        return json_error(str(exc), 404)


@router.post("/tools/ddl-sync/snapshots/import")
def api_import_ddl_snapshot(
    payload: DdlSnapshotImportPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return ToolkitService(ctx).import_ddl_snapshot(
            content=payload.content,
            filename=payload.filename,
            name=payload.name,
            default_schema=payload.default_schema,
            notes=payload.notes,
        )
    except Exception as exc:
        return json_error(str(exc), 400)


@router.delete("/tools/ddl-sync/snapshots/{snapshot_id}")
def api_delete_ddl_snapshot(
    snapshot_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Dict[str, Any]:
    deleted = ToolkitService(ctx).delete_ddl_snapshot(snapshot_id)
    return {"ok": True, "deleted": deleted}


@router.get("/tools/ddl-sync/snapshots/{snapshot_id}/export")
def api_export_ddl_snapshot(
    snapshot_id: str,
    fmt: str = Query(default="sql"),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Response:
    try:
        content, filename, media_type = ToolkitService(ctx).export_ddl_snapshot(snapshot_id, fmt=fmt)
        return file_download_response(
            content,
            filename,
            media_type=media_type,
            ascii_fallback=f"ddl_snapshot_{snapshot_id}.{fmt.lower()}",
        )
    except Exception as exc:
        return json_error(str(exc), 400)


@router.get("/audit/runs")
def api_list_audit_runs(
    tool_id: str = Query(default=""),
    connection_id: str = Query(default=""),
    status: str = Query(default=""),
    keyword: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=30, ge=1, le=200),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Dict[str, Any]:
    return ToolkitService(ctx).list_audit_runs(
        tool_id=tool_id,
        connection_id=connection_id,
        status=status,
        keyword=keyword,
        page=page,
        page_size=page_size,
    )


@router.get("/audit/runs/{run_id}")
def api_get_audit_run(
    run_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return ToolkitService(ctx).get_audit_run(run_id)
    except Exception as exc:
        return json_error(str(exc), 404)


@router.post("/audit/runs/{run_id}/terminate")
def api_terminate_audit_run(
    run_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return ToolkitService(ctx).terminate_audit_run(run_id)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/tasks/{task_id}/abort")
def api_abort_task(
    task_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return ToolkitService(ctx).abort_task(task_id)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.get("/audit/runs/{run_id}/export")
def api_export_audit_run(
    run_id: str,
    fmt: str = Query(default="xlsx"),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Response:
    try:
        content, filename, media_type = ToolkitService(ctx).export_audit_run(run_id, fmt=fmt)
        return file_download_response(
            content,
            filename,
            media_type=media_type,
            ascii_fallback=f"toolkit_audit_{run_id}.{fmt.lower()}",
        )
    except Exception as exc:
        return json_error(str(exc), 400)


@router.get("/presets")
def api_list_presets(
    tool_id: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
) -> Dict[str, Any]:
    return {"ok": True, "items": ToolkitService(ctx).list_presets(tool_id=tool_id)}


@router.post("/presets")
def api_save_preset(
    payload: PresetSavePayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        item = ToolkitService(ctx).save_preset(
            tool_id=payload.tool_id,
            name=payload.name,
            config=payload.config,
            description=payload.description,
            connection_id=payload.connection_id,
            preset_id=payload.preset_id,
        )
        return {"ok": True, "item": item}
    except Exception as exc:
        return json_error(str(exc), 400)


@router.delete("/presets/{preset_id}")
def api_delete_preset(
    preset_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Dict[str, Any]:
    deleted = ToolkitService(ctx).delete_preset(preset_id)
    return {"ok": True, "deleted": deleted}


@router.post("/ai/assist-params")
def api_ai_assist_params(
    payload: AIParamAssistPayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return ToolkitService(ctx).ai_assist_params(payload.instruction, payload.connection_id)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/ai/analyze-plan")
def api_ai_analyze_plan(
    payload: AIPlanAnalyzePayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return ToolkitService(ctx).ai_analyze_plan(payload.plan_result)
    except Exception as exc:
        return json_error(str(exc), 400)


@router.post("/ai/diagnose-run")
def api_ai_diagnose_run(
    payload: AIRunDiagnosePayload,
    ctx: PlatformContext = Depends(get_platform_context),
) -> Any:
    try:
        return ToolkitService(ctx).ai_diagnose_run(payload.run_id)
    except Exception as exc:
        return json_error(str(exc), 404)
