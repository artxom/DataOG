"""平台 Layer 3 团队共享工作区生命周期与引导式增量合并子路由."""

from __future__ import annotations

import sqlite3
from typing import Any, Dict, Optional
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, File, Form, Query, Response, UploadFile
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from core.platform.context import PlatformContext, get_platform_context
from core.platform.http_utils import json_error as _err
from core.platform.schemas import (
    WorkspaceCreatePayload,
    WorkspaceMergeExecutePayload,
    WorkspaceSwitchPayload,
    WorkspaceUpdatePayload,
)
from core.platform.storage_paths import redact_private_storage_paths

router = APIRouter()

# =========================================================================
# Layer 3 团队共享工作区与引导式增量合并中心 (WorkspaceManager)
# =========================================================================


def _safe_workspace_err(
    ctx: PlatformContext,
    exc: Exception,
    status_code: int = 400,
) -> JSONResponse:
    """对工作区接口错误做严格脱敏，确保绝不向前端泄露本地私有保险箱物理路径或内部文件名."""
    if isinstance(exc, sqlite3.DatabaseError):
        return _err("工作区文件损坏、结构异常或无法读取，请确认上传了有效的 .dataog.db / .db 文件", status_code)
    if isinstance(exc, OSError):
        return _err("本地工作区存储读写异常，请检查磁盘空间或文件权限后重试", status_code)
    msg = redact_private_storage_paths(str(exc or "操作失败"), ctx=ctx)
    return _err(msg, status_code)


def _check_workspace_activity_guard(
    ctx: PlatformContext,
    *,
    force: bool = False,
) -> Optional[JSONResponse]:
    """在执行工作区热切换/导入覆盖/合并前拦截运行中的活动任务（手动操作使用 include_cooldown=False）."""
    if force:
        return None
    activity_hub = getattr(ctx, "activity_hub", None)
    if activity_hub is None:
        return None
    has_fn = getattr(activity_hub, "has_blocking_activity", None)
    get_sum = getattr(activity_hub, "get_blocking_summary", None)
    is_busy = False
    summary: Dict[str, Any] = {}
    try:
        if callable(has_fn):
            is_busy = bool(has_fn(exclude_categories={"vcs_sync"}, include_cooldown=False))
            if is_busy and callable(get_sum):
                raw = get_sum(exclude_categories={"vcs_sync"}, include_cooldown=False)
                if isinstance(raw, dict):
                    summary = raw
        elif callable(get_sum):
            raw = get_sum(exclude_categories={"vcs_sync"}, include_cooldown=False)
            if isinstance(raw, dict):
                summary = raw
                is_busy = bool(raw.get("busy")) or int(raw.get("blocking_count") or 0) > 0
    except Exception:
        return None
    if not is_busy:
        return None
    items = [dict(it) for it in (summary.get("items") or []) if isinstance(it, dict)]
    cnt = int(summary.get("blocking_count") or len(items) or 1)
    reason = str(summary.get("reason") or "").strip()
    reason_suffix = f"（{reason}）" if reason else ""
    msg = redact_private_storage_paths(
        f"当前有 {cnt} 项运行中任务{reason_suffix}，切换或修改工作区将重置应用现场；如需继续请确认强制执行。",
        ctx=ctx,
    )
    return JSONResponse(
        status_code=409,
        content={
            "ok": False,
            "error": msg,
            "detail": msg,
            "code": "ACTIVE_TASKS_RUNNING",
            "blocking_count": cnt,
            "active_tasks": items,
        },
    )


@router.get("/workspaces")
def api_list_workspaces(ctx: PlatformContext = Depends(get_platform_context)):
    return {
        "ok": True,
        "storage_mode": "SEPARATED" if ctx.store.is_split_storage else "COMPAT",
        "active_workspace": ctx.workspace_hub.get_active_workspace_summary(),
        "workspaces": ctx.workspace_hub.list_workspaces(),
    }


@router.post("/workspaces")
def api_create_workspace(
    payload: WorkspaceCreatePayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    if payload.switch_immediately:
        blocked = _check_workspace_activity_guard(
            ctx, force=bool(payload.force or payload.force_when_busy)
        )
        if blocked is not None:
            return blocked
    try:
        created = ctx.workspace_hub.create_workspace(
            name=payload.name,
            description=payload.description,
            clone_from_workspace_id=payload.clone_from_workspace_id,
            switch_immediately=payload.switch_immediately,
        )
        return {
            "ok": True,
            "workspace": created,
            "active_workspace": ctx.workspace_hub.get_active_workspace_summary(),
            "workspaces": ctx.workspace_hub.list_workspaces(),
            "bootstrap": ctx.build_platform_bootstrap(),
            "message": f"已创建工作区 [{created.get('name', payload.name)}]",
        }
    except LookupError as exc:
        return _safe_workspace_err(ctx, exc, 404)
    except Exception as exc:
        return _safe_workspace_err(ctx, exc, 400)


@router.put("/workspaces/{workspace_id}")
def api_update_workspace(
    workspace_id: str,
    payload: WorkspaceUpdatePayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        updated = ctx.workspace_hub.update_workspace(
            workspace_id,
            name=payload.name,
            description=payload.description,
        )
        return {
            "ok": True,
            "workspace": updated,
            "active_workspace": ctx.workspace_hub.get_active_workspace_summary(),
            "workspaces": ctx.workspace_hub.list_workspaces(),
            "message": f"工作区 [{updated.get('name', '')}] 信息已更新",
        }
    except LookupError as exc:
        return _safe_workspace_err(ctx, exc, 404)
    except Exception as exc:
        return _safe_workspace_err(ctx, exc, 400)


@router.post("/workspaces/{workspace_id}/switch")
def api_switch_workspace(
    workspace_id: str,
    payload: Optional[WorkspaceSwitchPayload] = Body(default=None),
    force: bool = Query(default=False),
    ctx: PlatformContext = Depends(get_platform_context),
):
    eff_force = bool(
        force
        or (payload.force if payload is not None else False)
        or (payload.force_when_busy if payload is not None else False)
    )
    blocked = _check_workspace_activity_guard(ctx, force=eff_force)
    if blocked is not None:
        return blocked
    try:
        active = ctx.workspace_hub.switch_workspace(workspace_id)
        return {
            "ok": True,
            "active_workspace": active,
            "workspaces": ctx.workspace_hub.list_workspaces(),
            "bootstrap": ctx.build_platform_bootstrap(),
            "message": f"已切换至工作区 [{active.get('name', '')}]",
        }
    except LookupError as exc:
        return _safe_workspace_err(ctx, exc, 404)
    except Exception as exc:
        return _safe_workspace_err(ctx, exc, 400)


@router.delete("/workspaces/{workspace_id}")
def api_delete_workspace(
    workspace_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        ctx.workspace_hub.delete_workspace(workspace_id)
        return {
            "ok": True,
            "active_workspace": ctx.workspace_hub.get_active_workspace_summary(),
            "workspaces": ctx.workspace_hub.list_workspaces(),
            "message": "工作区已删除",
        }
    except LookupError as exc:
        return _safe_workspace_err(ctx, exc, 404)
    except Exception as exc:
        return _safe_workspace_err(ctx, exc, 400)


@router.get("/workspaces/export")
async def api_export_workspace(
    workspace_id: Optional[str] = Query(default=None),
    include_metadata_cache: bool = Query(default=True),
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        data, dl_name = await run_in_threadpool(
            ctx.workspace_hub.export_workspace_bytes,
            workspace_id,
            include_metadata_cache=include_metadata_cache,
        )
        encoded_fn = quote(dl_name)
        return Response(
            content=data,
            media_type="application/vnd.sqlite3",
            headers={
                "Content-Disposition": (
                    f"attachment; filename=workspace.dataog.db; filename*=UTF-8''{encoded_fn}"
                ),
                "X-Content-Type-Options": "nosniff",
            },
        )
    except LookupError as exc:
        return _safe_workspace_err(ctx, exc, 404)
    except Exception as exc:
        return _safe_workspace_err(ctx, exc, 400)


@router.post("/workspaces/import")
async def api_import_workspace_as_new(
    file: UploadFile = File(...),
    name: str = Form(default=""),
    description: str = Form(default=""),
    switch_immediately: bool = Form(default=True),
    force: bool = Form(default=False),
    ctx: PlatformContext = Depends(get_platform_context),
):
    if switch_immediately:
        blocked = _check_workspace_activity_guard(ctx, force=bool(force))
        if blocked is not None:
            return blocked
    try:
        raw_bytes = await file.read()
        res = await run_in_threadpool(
            ctx.workspace_hub.import_workspace_as_new,
            filename=file.filename or "imported.dataog.db",
            raw_bytes=raw_bytes,
            name=name,
            description=description,
            switch_immediately=switch_immediately,
        )
        return {
            "ok": True,
            **res,
            "active_workspace": ctx.workspace_hub.get_active_workspace_summary(),
            "workspaces": ctx.workspace_hub.list_workspaces(),
            "bootstrap": ctx.build_platform_bootstrap(),
            "message": f"已安全导入工作区 [{res.get('workspace', {}).get('name', '')}]",
        }
    except Exception as exc:
        return _safe_workspace_err(ctx, exc, 400)


@router.post("/workspaces/merge/inspect")
async def api_inspect_workspace_merge(
    file: UploadFile = File(...),
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        raw_bytes = await file.read()
        preview = await run_in_threadpool(
            ctx.workspace_hub.inspect_merge_source,
            filename=file.filename or "teammate.dataog.db",
            raw_bytes=raw_bytes,
        )
        return {"ok": True, **preview}
    except Exception as exc:
        return _safe_workspace_err(ctx, exc, 400)


@router.post("/workspaces/merge/execute")
async def api_execute_workspace_merge(
    payload: WorkspaceMergeExecutePayload,
    force: bool = Query(default=False),
    ctx: PlatformContext = Depends(get_platform_context),
):
    eff_force = bool(force or payload.force or payload.force_when_busy)
    blocked = _check_workspace_activity_guard(ctx, force=eff_force)
    if blocked is not None:
        return blocked
    try:
        res = await run_in_threadpool(
            ctx.workspace_hub.execute_merge,
            merge_token=payload.merge_token,
            selected_modules=payload.selected_modules,
            strategy=payload.strategy,
        )
        sm = res["summary"]
        return {
            "ok": True,
            **res,
            "bootstrap": ctx.build_platform_bootstrap(),
            "message": f"合并完成：新增 {sm['added']} 项，更新 {sm['updated']} 项，跳过 {sm['skipped']} 项",
        }
    except Exception as exc:
        return _safe_workspace_err(ctx, exc, 400)


