"""平台离线功能演示手册 (Wiki) 状态查询与压缩包解压安装子路由 (/api/platform/wiki/*)."""

from __future__ import annotations

import os

from fastapi import APIRouter, Depends, File, UploadFile
from starlette.concurrency import run_in_threadpool

from core.platform.context import PlatformContext, get_platform_context
from core.platform.http_utils import json_error as _err
from core.platform.schemas import WikiInstallPathPayload
from core.platform.wiki_hub import MAX_WIKI_ZIP_BYTES, WikiInstallError

router = APIRouter()

_UPLOAD_CHUNK_BYTES = 1024 * 1024  # 1 MB 流式写入临时文件，避免 75MB+ 大包常驻内存


@router.get("/wiki/status")
def api_wiki_status(ctx: PlatformContext = Depends(get_platform_context)):
    return {"ok": True, "wiki": ctx.wiki_hub.get_status()}


@router.post("/wiki/install-path")
async def api_wiki_install_path(
    payload: WikiInstallPathPayload,
    ctx: PlatformContext = Depends(get_platform_context),
):
    try:
        return await run_in_threadpool(ctx.wiki_hub.install_from_local_path, payload.zip_path)
    except WikiInstallError as exc:
        return _err(exc.message, 400)
    except Exception as exc:
        return _err(str(exc), 400)


@router.post("/wiki/upload")
async def api_wiki_upload(
    file: UploadFile = File(...),
    ctx: PlatformContext = Depends(get_platform_context),
):
    tmp_path = ctx.wiki_hub.create_temp_upload_path()
    try:
        written = 0
        with open(tmp_path, "wb") as out_fh:
            while True:
                chunk = await file.read(_UPLOAD_CHUNK_BYTES)
                if not chunk:
                    break
                written += len(chunk)
                if written > MAX_WIKI_ZIP_BYTES:
                    raise WikiInstallError(
                        "SIZE_LIMIT",
                        f"上传的压缩包超过 {MAX_WIKI_ZIP_BYTES // (1024 * 1024)} MB 安全上限",
                    )
                out_fh.write(chunk)
        return await run_in_threadpool(
            ctx.wiki_hub.install_from_local_path,
            tmp_path,
            source_mode="upload",
            display_name=file.filename or "wiki.zip",
        )
    except WikiInstallError as exc:
        return _err(exc.message, 400)
    except Exception as exc:
        return _err(str(exc), 400)
    finally:
        try:
            await file.close()
        except Exception:
            pass
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
