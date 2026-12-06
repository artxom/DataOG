"""平台外置应用插件管理子路由 (/api/platform/plugins/*)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Query, UploadFile
from starlette.concurrency import run_in_threadpool

from core.platform.context import PlatformContext, get_platform_context
from core.platform.http_utils import file_download_response, json_error as _err
from core.platform.plugin_package import MAX_PLUGIN_PACKAGE_BYTES, PluginVerificationError
from core.platform.plugin_sdk_exporter import (
    PluginWorkspaceExistsError,
    PluginWorkspaceForbiddenError,
    create_plugin_workspace_in_repo,
    export_plugin_sdk_zip_bytes,
    get_plugin_sdk_meta,
)
from core.platform.schemas import PluginSdkExportPayload
from core.platform.storage_paths import redact_private_storage_paths

router = APIRouter()


async def _read_plugin_upload_bounded(file: UploadFile) -> bytes:
    raw = await file.read(MAX_PLUGIN_PACKAGE_BYTES + 1)
    if len(raw) > MAX_PLUGIN_PACKAGE_BYTES:
        raise PluginVerificationError(
            "SIZE_LIMIT", f"插件包体积超过 {MAX_PLUGIN_PACKAGE_BYTES // (1024 * 1024)} MB 安全上限"
        )
    return raw


@router.get("/plugins/status")
def api_plugins_status(ctx: PlatformContext = Depends(get_platform_context)):
    return {"ok": True, "plugin_hub": ctx.plugin_hub.get_status()}


@router.get("/plugins/sdk/meta")
def api_plugins_sdk_meta(ctx: PlatformContext = Depends(get_platform_context)):
    return get_plugin_sdk_meta(ctx.app_version)


@router.post("/plugins/sdk/create-workspace")
async def api_plugins_sdk_create_workspace(
    payload: PluginSdkExportPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        res = await run_in_threadpool(
            create_plugin_workspace_in_repo,
            plugin_id=payload.plugin_id,
            name=payload.name,
            summary=payload.summary,
            version=payload.version,
            author=payload.author,
            icon_preset=payload.icon_preset,
            icon_gradient=payload.icon_gradient,
            order=payload.order,
            reset_on_workspace_switch=payload.reset_on_workspace_switch,
            include_workspace_table=payload.include_workspace_table,
            workspace_table_name=payload.workspace_table_name,
            include_private_table=payload.include_private_table,
            private_table_name=payload.private_table_name,
            goal_brief=payload.goal_brief,
        )
        ctx.store.add_log(
            "INFO",
            "plugin_sdk",
            f"已在主仓创建新插件工作区: {res['workspace_rel_path']} (v{res['version']})",
        )
        return res
    except PluginWorkspaceForbiddenError as exc:
        return _err(str(exc), 403)
    except PluginWorkspaceExistsError as exc:
        return _err(str(exc), 409)
    except ValueError as exc:
        return _err(str(exc), 400)
    except Exception as exc:
        ctx.store.add_log(
            "ERROR",
            "plugin_sdk",
            f"创建插件工作区失败: {redact_private_storage_paths(type(exc).__name__)}",
        )
        return _err("创建插件工作区失败，请检查目录权限或配置参数", 400)


@router.post("/plugins/sdk/export")
async def api_plugins_sdk_export(
    payload: PluginSdkExportPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        zip_bytes, filename, meta = await run_in_threadpool(
            export_plugin_sdk_zip_bytes,
            plugin_id=payload.plugin_id,
            name=payload.name,
            summary=payload.summary,
            version=payload.version,
            author=payload.author,
            icon_preset=payload.icon_preset,
            icon_gradient=payload.icon_gradient,
            order=payload.order,
            reset_on_workspace_switch=payload.reset_on_workspace_switch,
            include_workspace_table=payload.include_workspace_table,
            workspace_table_name=payload.workspace_table_name,
            include_private_table=payload.include_private_table,
            private_table_name=payload.private_table_name,
            goal_brief=payload.goal_brief,
            wrap_root_dir=True,
        )
        ctx.store.add_log(
            "INFO",
            "plugin_sdk",
            f"导出新工具 Init 开发包: {meta['plugin_id']} v{meta['version']}",
        )
        return file_download_response(
            zip_bytes,
            filename,
            media_type="application/zip",
            ascii_fallback=filename,
        )
    except Exception as exc:
        return _err(str(exc), 400)


@router.post("/plugins/inspect")
async def api_plugins_inspect(
    file: UploadFile = File(...),
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        raw = await _read_plugin_upload_bounded(file)
        return await run_in_threadpool(
            ctx.plugin_hub.inspect_plugin_bytes, raw, file.filename or ""
        )
    except PluginVerificationError as exc:
        return _err(exc.message, 400)
    except Exception as exc:
        return _err(str(exc), 400)


@router.post("/plugins/upload")
async def api_plugins_upload(
    file: UploadFile = File(...),
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        raw = await _read_plugin_upload_bounded(file)
        return await run_in_threadpool(
            ctx.plugin_hub.install_plugin_bytes, raw, file.filename or ""
        )
    except PluginVerificationError as exc:
        return _err(exc.message, 400)
    except Exception as exc:
        return _err(str(exc), 400)


@router.post("/plugins/scan")
async def api_plugins_scan(ctx: PlatformContext = Depends(get_platform_context)):
    try:
        return await run_in_threadpool(ctx.plugin_hub.scan_install_dir_plugins)
    except Exception as exc:
        return _err(str(exc), 400)


@router.post("/plugins/{plugin_id}/enable")
def api_plugins_enable(
    plugin_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        return ctx.plugin_hub.set_plugin_enabled(plugin_id, True)
    except Exception as exc:
        return _err(str(exc), 400)


@router.post("/plugins/{plugin_id}/disable")
def api_plugins_disable(
    plugin_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        return ctx.plugin_hub.set_plugin_enabled(plugin_id, False)
    except Exception as exc:
        return _err(str(exc), 400)


@router.post("/plugins/{plugin_id}/rollback")
def api_plugins_rollback(
    plugin_id: str,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        return ctx.plugin_hub.rollback_plugin(plugin_id)
    except Exception as exc:
        return _err(str(exc), 400)


@router.delete("/plugins/{plugin_id}")
def api_plugins_uninstall(
    plugin_id: str,
    purge_data: bool = Query(default=False),
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        return ctx.plugin_hub.uninstall_plugin(plugin_id, purge_data=purge_data)
    except Exception as exc:
        return _err(str(exc), 400)
