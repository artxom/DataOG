"""平台级全局运行态活动监视器、心跳租约与系统资源观测子路由 (/api/platform/activity/*)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from core.platform.context import PlatformContext, get_platform_context
from core.platform.http_utils import json_error as _err

router = APIRouter()

_NO_CACHE_HEADERS = {"Cache-Control": "no-store, no-cache, must-revalidate"}


class ActivityHeartbeatPayload(BaseModel):
    client_id: str = Field(default="default", max_length=120)
    active_leases: List[Dict[str, Any]] = Field(default_factory=list)
    open_apps: List[Dict[str, Any]] = Field(default_factory=list)
    ttl_sec: float = Field(default=15.0, ge=3.0, le=120.0)


class ActivityLeaseCreatePayload(BaseModel):
    source: str = Field(default="platform", max_length=80)
    source_label: str = Field(default="", max_length=80)
    title: str = Field(..., min_length=1, max_length=200)
    stage: str = Field(default="", max_length=120)
    detail: str = Field(default="", max_length=500)
    category: str = Field(default="lease", max_length=60)
    blocking: bool = True
    ttl_sec: float = Field(default=60.0, ge=1.0, le=86400.0)
    metadata: Dict[str, Any] = Field(default_factory=dict)


class ActivityLeaseHeartbeatPayload(BaseModel):
    stage: Optional[str] = Field(default=None, max_length=120)
    detail: Optional[str] = Field(default=None, max_length=500)
    percent: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    ttl_sec: Optional[float] = Field(default=None, ge=1.0, le=86400.0)
    metadata: Optional[Dict[str, Any]] = None


@router.get("/activity/summary")
async def api_activity_summary(
    ctx: PlatformContext = Depends(get_platform_context),
):
    summary = await run_in_threadpool(ctx.activity_hub.get_summary)
    return JSONResponse(
        content={"ok": True, **summary},
        headers=_NO_CACHE_HEADERS,
    )


@router.get("/activity/snapshot")
async def api_activity_snapshot(
    include_resources: bool = Query(default=True),
    force: bool = Query(default=False),
    ctx: PlatformContext = Depends(get_platform_context),
):
    snapshot = await run_in_threadpool(
        lambda: ctx.activity_hub.get_snapshot(
            include_resources=include_resources,
            force_sample=force,
        )
    )
    return JSONResponse(
        content={"ok": True, **snapshot},
        headers=_NO_CACHE_HEADERS,
    )


@router.post("/activity/heartbeat")
async def api_activity_heartbeat(
    payload: Optional[ActivityHeartbeatPayload] = Body(default=None),
    ctx: PlatformContext = Depends(get_platform_context),
):
    eff = payload or ActivityHeartbeatPayload()
    summary = await run_in_threadpool(
        lambda: ctx.activity_hub.ingest_frontend_heartbeat(
            client_id=eff.client_id,
            active_leases=eff.active_leases,
            open_apps=eff.open_apps,
            ttl_sec=eff.ttl_sec,
        )
    )
    return JSONResponse(
        content={"ok": True, **summary},
        headers=_NO_CACHE_HEADERS,
    )


@router.post("/activity/leases")
async def api_activity_acquire_lease(
    payload: ActivityLeaseCreatePayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    lease_id = await run_in_threadpool(
        lambda: ctx.activity_hub.acquire_lease(
            source=payload.source,
            source_label=payload.source_label,
            title=payload.title,
            stage=payload.stage,
            detail=payload.detail,
            category=payload.category,
            blocking=payload.blocking,
            ttl_sec=payload.ttl_sec,
            metadata=payload.metadata,
        )
    )
    lease = await run_in_threadpool(lambda: ctx.activity_hub.heartbeat(lease_id))
    return JSONResponse(
        content={"ok": True, "lease_id": lease_id, "lease": lease},
        headers=_NO_CACHE_HEADERS,
    )


@router.post("/activity/leases/{lease_id}/heartbeat")
async def api_activity_renew_lease(
    lease_id: str,
    payload: Optional[ActivityLeaseHeartbeatPayload] = Body(default=None),
    ctx: PlatformContext = Depends(get_platform_context),
):
    eff = payload or ActivityLeaseHeartbeatPayload()
    lease = await run_in_threadpool(
        lambda: ctx.activity_hub.heartbeat(
            lease_id,
            stage=eff.stage,
            detail=eff.detail,
            percent=eff.percent,
            ttl_sec=eff.ttl_sec,
            metadata=eff.metadata,
        )
    )
    if lease is None:
        return _err("未找到对应活动租约或租约已过期", 404)
    return JSONResponse(
        content={"ok": True, "renewed": True, "lease_id": lease_id, "lease": lease},
        headers=_NO_CACHE_HEADERS,
    )


@router.delete("/activity/leases/{lease_id}")
async def api_activity_release_lease(
    lease_id: str,
    status: str = Query(default="completed"),
    detail: str = Query(default=""),
    ctx: PlatformContext = Depends(get_platform_context),
):
    released = await run_in_threadpool(
        lambda: ctx.activity_hub.release_lease(lease_id, status=status, detail=detail)
    )
    return JSONResponse(
        content={"ok": True, "released": released, "lease_id": lease_id},
        headers=_NO_CACHE_HEADERS,
    )


@router.post("/activity/tasks/{activity_id}/cancel")
async def api_activity_cancel_task(
    activity_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
):
    res = await run_in_threadpool(ctx.activity_hub.cancel_activity, activity_id)
    return JSONResponse(content=res, headers=_NO_CACHE_HEADERS)
