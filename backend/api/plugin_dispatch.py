"""插件路由分发入口（契约一的宿主侧落点）。

插件路由不进 FastAPI 路由表：核心只挂两条常驻分发路由，鉴权在
宿主侧先行（用户侧 get_current_user、管理侧 get_current_admin），
再按注册表状态分发——插件未启用/未登记/无此路由一律 404（设计稿
口径：不用动态卸 router，靠网关断流）。分发端点是 async 只为读
请求体，真正的处理在 host.dispatch 里同步完成（函数体内不直接
调 db 方法，合 check_blocking_routes 口径）。
"""
from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from backend import go_biz, models
from backend.api.admin_core import get_current_admin
from backend.api.user import get_current_user
from backend.database import get_db
from backend.plugins.host import host as plugin_host

logger = logging.getLogger(__name__)

_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]

user_router = APIRouter(prefix="/api/plugins", tags=["plugins"])
admin_router = APIRouter(prefix="/api/admin/plugins",
                         tags=["admin-plugins-dispatch"])


async def _read_body(request: Request):
    raw = await request.body()
    if not raw:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else {"value": parsed}


@user_router.api_route("/{plugin_id}/{path:path}", methods=_METHODS)
async def dispatch_user(plugin_id: str, path: str, request: Request,
                        current_user: models.WebUser = Depends(get_current_user),
                        db: Session = Depends(get_db)):
    # Go biz 灰度·插件分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地宿主分发（与开关关时逐字一致）。
    # 先缓存原始体供写面转发用（_read_body 复用同一缓存）。
    await request.body()
    _fwd = go_biz.maybe_forward_biz(request, current_user, db,
                                    face="plugins")
    if _fwd is not None:
        return _fwd
    body = await _read_body(request)
    status, payload = plugin_host.dispatch(
        db, plugin_id, "user", request.method, path,
        query=dict(request.query_params), body=body,
        user_info={"user_id": current_user.id,
                   "username": current_user.username})
    return JSONResponse(status_code=status, content=payload)


def _audit_admin_dispatch(admin_id: int, plugin_id: str, method: str,
                          path: str, ip) -> None:
    """插件管理面分发审计（同步函数，下放线程池执行）。

    插件内部做了什么由插件自理；宿主只留一条「谁在何时调用了哪个
    插件的管理接口」的痕迹，细节不记请求体（check_admin_audit_
    coverage 口径）。审计失败不许拖垮分发本身。
    """
    try:
        from backend.api.admin_core import _audit
        from backend.database import SessionLocal

        db = SessionLocal()
        try:
            _audit(db, admin_id, "plugin_admin_dispatch", "plugin", None,
                   {"plugin_id": plugin_id, "method": method, "path": path},
                   ip=ip)
            db.commit()
        finally:
            db.close()
    except Exception:  # noqa: BLE001
        logger.warning("插件管理分发审计写入失败 plugin=%s", plugin_id,
                       exc_info=True)


@admin_router.api_route("/{plugin_id}/ext/{path:path}", methods=_METHODS)
async def dispatch_admin(plugin_id: str, path: str, request: Request,
                         admin: models.WebUser = Depends(get_current_admin),
                         db: Session = Depends(get_db)):
    # Go biz 灰度·插件分面（G8）：同 dispatch_user 口径。转发
    # 命中时宿主侧分发审计不写——Go 侧分发自带审计行（S1 对拍
    # 口径），双边不重复记账。
    await request.body()
    _fwd = go_biz.maybe_forward_biz(request, admin, db,
                                    face="plugins")
    if _fwd is not None:
        return _fwd
    body = await _read_body(request)
    status, payload = plugin_host.dispatch(
        db, plugin_id, "admin", request.method, path,
        query=dict(request.query_params), body=body,
        user_info={"user_id": admin.id, "username": admin.username,
                   "admin": True})
    if request.method != "GET" and status < 400:
        await run_in_threadpool(
            _audit_admin_dispatch, admin.id, plugin_id, request.method,
            path, request.client.host if request.client else None)
    return JSONResponse(status_code=status, content=payload)
