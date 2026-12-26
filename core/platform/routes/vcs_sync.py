"""平台 Git / SVN 团队工作区自动版本同步与回退子路由 (/api/platform/vcs/*)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Body, Depends, File, Form, Query, UploadFile
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from core.platform.context import PlatformContext, get_platform_context
from core.platform.http_utils import json_error as _err
from core.platform.schemas import (
    VcsDistInstallPayload,
    VcsDistPreferencePayload,
    VcsSyncCommitPayload,
    VcsSyncConfigPayload,
    VcsSyncDetectToolPayload,
    VcsSyncDisconnectPayload,
    VcsSyncRequest,
    VcsSyncRollbackPayload,
    VcsSyncTestPayload,
)
from core.platform.storage_paths import redact_private_storage_paths
from core.platform.vcs_sync.distribution import MAX_DIST_PACKAGE_BYTES
from core.platform.vcs_sync.hub import ActiveTasksBlockingError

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


def _active_tasks_409(ctx: PlatformContext, exc: ActiveTasksBlockingError) -> JSONResponse:
    msg = redact_private_storage_paths(
        ctx.vcs_sync_hub._redact(str(exc.message or exc)),
        ctx=ctx,
    )
    return JSONResponse(
        status_code=409,
        content={
            "ok": False,
            "error": msg,
            "detail": msg,
            "code": "ACTIVE_TASKS_RUNNING",
            "blocking_count": int(exc.blocking_count or len(exc.active_tasks) or 1),
            "active_tasks": list(exc.active_tasks or []),
        },
    )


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
        eff_force = bool(raw.pop("force", False) or raw.pop("force_when_busy", False))
        res = await run_in_threadpool(
            ctx.vcs_sync_hub.save_config,
            raw,
            sync_immediately=sync_now,
            force=eff_force,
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
    except ActiveTasksBlockingError as exc:
        return _active_tasks_409(ctx, exc)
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
    payload: Optional[VcsSyncRequest] = Body(default=None),
    force: bool = Query(default=False),
    ctx: PlatformContext = Depends(get_platform_context),
):
    eff_force = bool(
        force
        or (payload.force if payload is not None else False)
        or (payload.force_when_busy if payload is not None else False)
    )
    try:
        sync_res = await run_in_threadpool(
            ctx.vcs_sync_hub.sync_now,
            trigger="manual",
            force=eff_force,
        )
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
    except ActiveTasksBlockingError as exc:
        return _active_tasks_409(ctx, exc)
    except Exception as exc:
        return _safe_vcs_err(ctx, exc, 400)


@router.post("/vcs/commit")
async def api_vcs_force_commit(
    payload: Optional[VcsSyncCommitPayload] = Body(default=None),
    force_when_busy: bool = Query(default=False),
    ctx: PlatformContext = Depends(get_platform_context),
):
    eff_payload = payload if payload is not None else VcsSyncCommitPayload()
    eff_override = bool(force_when_busy or eff_payload.force_when_busy)
    try:
        res = await run_in_threadpool(
            ctx.vcs_sync_hub.force_commit,
            message=eff_payload.message,
            force=eff_payload.force,
            force_when_busy=eff_override,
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
    except ActiveTasksBlockingError as exc:
        return _active_tasks_409(ctx, exc)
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
    force: bool = Query(default=False),
    ctx: PlatformContext = Depends(get_platform_context),
):
    eff_force = bool(force or payload.force or payload.force_when_busy)
    try:
        res = await run_in_threadpool(
            ctx.vcs_sync_hub.rollback_to_revision,
            payload.revision,
            push_as_new_commit=payload.push_as_new_commit,
            message=payload.message,
            force=eff_force,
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
    except ActiveTasksBlockingError as exc:
        return _active_tasks_409(ctx, exc)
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


async def _read_dist_upload_bounded(file: UploadFile) -> bytes:
    raw = await file.read(MAX_DIST_PACKAGE_BYTES + 1)
    if len(raw) > MAX_DIST_PACKAGE_BYTES:
        raise ValueError(f"分发包体积超过 {MAX_DIST_PACKAGE_BYTES // (1024 * 1024)} MB 安全上限")
    return raw


@router.get("/vcs/distribution")
async def api_vcs_distribution_list(
    refresh: bool = Query(default=False),
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        dist = await run_in_threadpool(ctx.vcs_sync_hub.get_distribution, refresh=refresh)
        return {"ok": True, "distribution": dist}
    except Exception as exc:
        return _safe_vcs_err(ctx, exc, 400)


@router.post("/vcs/distribution/refresh")
async def api_vcs_distribution_refresh(
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        dist = await run_in_threadpool(ctx.vcs_sync_hub.get_distribution, refresh=True)
        vcs_summary = await run_in_threadpool(ctx.vcs_sync_hub.get_bootstrap_summary)
        pending_cnt = int((dist.get("summary") or {}).get("pending_count") or 0)
        msg = (
            f"已检查仓库分发目录，发现 {pending_cnt} 项可安装的更新或插件"
            if pending_cnt > 0
            else "已检查仓库分发目录，当前无新增可安装项"
        )
        return {
            "ok": True,
            "distribution": dist,
            "vcs_sync": vcs_summary,
            "message": msg,
        }
    except Exception as exc:
        return _safe_vcs_err(ctx, exc, 400)


@router.post("/vcs/distribution/inspect")
async def api_vcs_distribution_inspect(
    file: UploadFile = File(...),
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        raw = await _read_dist_upload_bounded(file)
        info = await run_in_threadpool(
            ctx.vcs_sync_hub.inspect_distribution_upload,
            raw,
            file.filename or "",
        )
        return info
    except Exception as exc:
        return _safe_vcs_err(ctx, exc, 400)


@router.post("/vcs/distribution/publish")
async def api_vcs_distribution_publish(
    file: UploadFile = File(...),
    note: str = Form(default=""),
    replace_existing: bool = Form(default=True),
    commit_message: str = Form(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        raw = await _read_dist_upload_bounded(file)
        res = await run_in_threadpool(
            ctx.vcs_sync_hub.publish_distribution_package,
            raw,
            file.filename or "",
            note=note,
            replace_existing=bool(replace_existing),
            commit_message=commit_message,
        )
        vcs_summary = await run_in_threadpool(ctx.vcs_sync_hub.get_bootstrap_summary)
        return {**res, "vcs_sync": vcs_summary}
    except Exception as exc:
        return _safe_vcs_err(ctx, exc, 400)


@router.post("/vcs/distribution/install")
async def api_vcs_distribution_install(
    payload: VcsDistInstallPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        items_dicts = [it.model_dump() for it in payload.items]
        res = await run_in_threadpool(ctx.vcs_sync_hub.install_distribution_items, items_dicts)
        vcs_summary = await run_in_threadpool(ctx.vcs_sync_hub.get_bootstrap_summary)
        if not res.get("ok"):
            return _err(str(res.get("message") or "安装团队分发内容失败"), 400)
        return {**res, "vcs_sync": vcs_summary}
    except Exception as exc:
        return _safe_vcs_err(ctx, exc, 400)


@router.post("/vcs/distribution/preference")
async def api_vcs_distribution_preference(
    payload: VcsDistPreferencePayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        batch_items = [it.model_dump() for it in payload.items] if payload.items else None
        res = await run_in_threadpool(
            ctx.vcs_sync_hub.update_distribution_preference,
            action=payload.action,
            kind=payload.kind,
            target_id=payload.target_id,
            version=payload.version,
            title=payload.title,
            items=batch_items,
        )
        vcs_summary = await run_in_threadpool(ctx.vcs_sync_hub.get_bootstrap_summary)
        return {**res, "vcs_sync": vcs_summary}
    except Exception as exc:
        return _safe_vcs_err(ctx, exc, 400)


@router.delete("/vcs/distribution/item")
async def api_vcs_distribution_remove(
    rel_path: str = Query(..., min_length=1, max_length=512),
    commit_message: str = Query(default="", max_length=240),
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        res = await run_in_threadpool(
            ctx.vcs_sync_hub.remove_distribution_item,
            rel_path,
            commit_message=commit_message,
        )
        vcs_summary = await run_in_threadpool(ctx.vcs_sync_hub.get_bootstrap_summary)
        return {**res, "vcs_sync": vcs_summary}
    except LookupError as exc:
        return _safe_vcs_err(ctx, exc, 404)
    except Exception as exc:
        return _safe_vcs_err(ctx, exc, 400)
