"""平台 Git / SVN 团队工作区自动版本同步与回退子路由 (/api/platform/vcs/*)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from core.platform.context import PlatformContext, get_platform_context
from core.platform.http_utils import json_error as _err
from core.platform.schemas import (
    VcsSyncCommitPayload,
    VcsSyncConfigPayload,
    VcsSyncDetectToolPayload,
    VcsSyncDisconnectPayload,
    VcsSyncRollbackPayload,
    VcsSyncTestPayload,
)
from core.platform.storage_paths import redact_private_storage_paths

router = APIRouter()


def _safe_vcs_err(
    ctx: PlatformContext,
    exc: Exception,
    status_code: int = 400,
    *,
    extra_secrets: tuple[str, ...] = (),
) -> JSONResponse:
    raw = str(exc or "版本同步操作失败")
    msg = ctx.vcs_sync_hub._redact(raw, extra_secrets=extra_secrets)
    msg = redact_private_storage_paths(msg, ctx=ctx)
    return _err(msg, status_code)


@router.get("/vcs/status")
async def api_vcs_status(
    include_dirty_check: bool = Query(default=True),
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        data = await run_in_threadpool(
            ctx.vcs_sync_hub.get_status,
            include_dirty_check=include_dirty_check,
        )
        return {"ok": True, **data}
    except Exception as exc:
        return _safe_vcs_err(ctx, exc, 400)


@router.get("/vcs/progress")
async def api_vcs_progress(
    ctx: PlatformContext = Depends(get_platform_context),
):
    return {"ok": True, **ctx.vcs_sync_hub.get_progress()}


@router.put("/vcs/config")
async def api_vcs_save_config(
    payload: VcsSyncConfigPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        raw = payload.model_dump(exclude_unset=True)
        sync_now = bool(raw.pop("sync_immediately", False))
        res = await run_in_threadpool(
            ctx.vcs_sync_hub.save_config,
            raw,
            sync_immediately=sync_now,
        )
        sync_res = res.get("sync_result")
        out = {
            "ok": True,
            **res["status"],
            "sync_result": sync_res,
            "message": (
                sync_res.get("message")
                if isinstance(sync_res, dict) and sync_res.get("message")
                else "版本同步配置已保存"
            ),
        }
        if isinstance(sync_res, dict) and sync_res.get("workspace_changed"):
            out["bootstrap"] = await run_in_threadpool(ctx.build_platform_bootstrap)
        return out
    except Exception as exc:
        extra = (str(payload.password),) if payload.password else ()
        return _safe_vcs_err(ctx, exc, 400, extra_secrets=extra)


@router.post("/vcs/detect-tool")
async def api_vcs_detect_tool(
    payload: VcsSyncDetectToolPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        res = await run_in_threadpool(
            ctx.vcs_sync_hub.detect_tool,
            provider=payload.provider,
            cli_path=payload.cli_path,
        )
        return res
    except Exception as exc:
        return _safe_vcs_err(ctx, exc, 400)


@router.post("/vcs/test")
async def api_vcs_test_connection(
    payload: VcsSyncTestPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        raw = payload.model_dump(exclude_unset=True)
        res = await run_in_threadpool(ctx.vcs_sync_hub.test_connection, raw)
        return res
    except Exception as exc:
        extra = (str(payload.password),) if payload.password else ()
        return _safe_vcs_err(ctx, exc, 400, extra_secrets=extra)


@router.post("/vcs/sync")
async def api_vcs_sync_now(
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        sync_res = await run_in_threadpool(ctx.vcs_sync_hub.sync_now, trigger="manual")
        status_data = await run_in_threadpool(ctx.vcs_sync_hub.get_status)
        out = {
            "ok": True,
            **status_data,
            "sync_result": sync_res,
            "message": sync_res.get("message") or "同步完成",
        }
        if sync_res.get("workspace_changed"):
            out["bootstrap"] = await run_in_threadpool(ctx.build_platform_bootstrap)
        return out
    except Exception as exc:
        return _safe_vcs_err(ctx, exc, 400)


@router.post("/vcs/commit")
async def api_vcs_force_commit(
    payload: VcsSyncCommitPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        res = await run_in_threadpool(
            ctx.vcs_sync_hub.force_commit,
            message=payload.message,
            force=payload.force,
        )
        status_data = await run_in_threadpool(ctx.vcs_sync_hub.get_status)
        out = {
            "ok": True,
            **status_data,
            "sync_result": res,
            "receipt": res.get("receipt"),
            "message": res.get("message") or "已提交至远端仓库",
        }
        if res.get("workspace_changed"):
            out["bootstrap"] = await run_in_threadpool(ctx.build_platform_bootstrap)
        return out
    except Exception as exc:
        return _safe_vcs_err(ctx, exc, 400)


@router.get("/vcs/history")
async def api_vcs_history(
    limit: int = Query(default=30, ge=1, le=200),
    refresh: bool = Query(default=True),
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        hist = await run_in_threadpool(
            ctx.vcs_sync_hub.list_history,
            limit=limit,
            refresh=refresh,
        )
        return {"ok": True, **hist}
    except Exception as exc:
        return _safe_vcs_err(ctx, exc, 400)


@router.post("/vcs/rollback")
async def api_vcs_rollback(
    payload: VcsSyncRollbackPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        res = await run_in_threadpool(
            ctx.vcs_sync_hub.rollback_to_revision,
            payload.revision,
            push_as_new_commit=payload.push_as_new_commit,
            message=payload.message,
        )
        status_data = await run_in_threadpool(ctx.vcs_sync_hub.get_status)
        boot = await run_in_threadpool(ctx.build_platform_bootstrap)
        return {
            "ok": True,
            **status_data,
            "rollback_result": res,
            "receipt": res.get("receipt"),
            "bootstrap": boot,
            "message": res.get("message") or "版本回退完成",
        }
    except LookupError as exc:
        return _safe_vcs_err(ctx, exc, 404)
    except Exception as exc:
        return _safe_vcs_err(ctx, exc, 400)


@router.post("/vcs/disconnect")
async def api_vcs_disconnect(
    payload: VcsSyncDisconnectPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        status_data = await run_in_threadpool(
            ctx.vcs_sync_hub.disconnect,
            clear_credentials=payload.clear_credentials,
            clear_cache=payload.clear_cache,
        )
        return {
            "ok": True,
            **status_data,
            "message": "已停用版本同步",
        }
    except Exception as exc:
        return _safe_vcs_err(ctx, exc, 400)
