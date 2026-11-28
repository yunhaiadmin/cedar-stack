"""管理端插件管理 API（插件体系一期）。

列表/详情/启停/配置/安装/卸载。启停热生效：状态落注册表后立刻让
宿主 apply_state（启用重新注册四类能力、禁用全断），不重启进程。
写端点全量审计（_audit）；安装只放行官方签名包（packages 口径）。
端点一律同步 def：安装要读上传文件字节、启停要同步落库+装配，
放线程池执行（与 check_blocking_routes 口径一致）。
"""
from __future__ import annotations

import logging
import shutil
from pathlib import Path

from fastapi import (APIRouter, Body, Depends, File, HTTPException, Request,
                     UploadFile)
from sqlalchemy.orm import Session

from backend import models
from backend.api.admin_core import _audit, get_current_admin
from backend.database import get_db
from backend.plugins import packages, registry
from backend.plugins.host import host as plugin_host
from backend.plugins.manifest import ManifestError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/admin/plugins", tags=["admin-plugins"])


def _config_view(db: Session, row) -> dict:
    manifest = registry.manifest_of(row)
    secret_keys = {f["key"] for f in manifest.get("config_spec") or []
                   if f.get("type") == "secret"}
    out = {}
    for key, value in registry.get_config(db, row.id).items():
        out[key] = "******" if key in secret_keys and value else value
    return out


def _row_view(db: Session, row, *, detail: bool = False) -> dict:
    manifest = registry.manifest_of(row)
    view = {
        "id": row.id,
        "name": row.name,
        "version": row.version,
        "status": row.status,
        "runtime": row.runtime,
        "signature_status": row.signature_status,
        "source": row.source,
        "description": manifest.get("description") or "",
        "author": manifest.get("author") or "",
        "capabilities": manifest.get("capabilities") or [],
        "permissions": manifest.get("permissions") or [],
        "error_count": int(row.error_count or 0),
        "last_error": row.last_error,
        "installed_at": row.installed_at.isoformat()
        if row.installed_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }
    if detail:
        view["config_spec"] = manifest.get("config_spec") or []
        view["config"] = _config_view(db, row)
        view["install_path"] = row.install_path
    return view


def _get_row_or_404(db: Session, plugin_id: str):
    row = registry.get_row(db, plugin_id)
    if row is None:
        raise HTTPException(status_code=404, detail="插件不存在")
    return row


def _ip(request: Request):
    return request.client.host if request.client else None


@router.get("")
def list_plugins(admin: models.WebUser = Depends(get_current_admin),
                 db: Session = Depends(get_db)):
    rows = registry.list_rows(db)
    return {"plugins": [_row_view(db, row) for row in rows]}


@router.get("/{plugin_id}")
def get_plugin(plugin_id: str,
               admin: models.WebUser = Depends(get_current_admin),
               db: Session = Depends(get_db)):
    row = _get_row_or_404(db, plugin_id)
    return _row_view(db, row, detail=True)


@router.post("/{plugin_id}/enable")
def enable_plugin(plugin_id: str, request: Request,
                  admin: models.WebUser = Depends(get_current_admin),
                  db: Session = Depends(get_db)):
    _get_row_or_404(db, plugin_id)
    try:
        row = registry.set_enabled(db, plugin_id, True)
    except registry.PluginStateError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    plugin_host.apply_state(plugin_id)
    _audit(db, admin, "plugin_enable", "plugin", None,
           {"plugin_id": plugin_id}, ip=_ip(request))
    db.commit()
    return _row_view(db, row, detail=True)


@router.post("/{plugin_id}/disable")
def disable_plugin(plugin_id: str, request: Request,
                   admin: models.WebUser = Depends(get_current_admin),
                   db: Session = Depends(get_db)):
    _get_row_or_404(db, plugin_id)
    row = registry.set_enabled(db, plugin_id, False)
    plugin_host.apply_state(plugin_id)
    _audit(db, admin, "plugin_disable", "plugin", None,
           {"plugin_id": plugin_id}, ip=_ip(request))
    db.commit()
    return _row_view(db, row, detail=True)


@router.put("/{plugin_id}/config")
def save_plugin_config(plugin_id: str, request: Request,
                       payload: dict = Body(...),
                       admin: models.WebUser = Depends(get_current_admin),
                       db: Session = Depends(get_db)):
    row = _get_row_or_404(db, plugin_id)
    try:
        registry.save_config(db, plugin_id, payload or {})
    except registry.PluginStateError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    _audit(db, admin, "plugin_config", "plugin", None,
           {"plugin_id": plugin_id, "keys": sorted((payload or {}).keys())},
           ip=_ip(request))
    db.commit()
    return _row_view(db, row, detail=True)


@router.post("/install")
def install_plugin(request: Request,
                   file: UploadFile = File(...),
                   admin: models.WebUser = Depends(get_current_admin),
                   db: Session = Depends(get_db)):
    data = file.file.read()
    try:
        row = packages.install_package(
            db, data, source=registry.SOURCE_UPLOAD)
    except (packages.PackageError, ManifestError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if row.status == registry.STATUS_ENABLED:
        plugin_host.apply_state(row.id)
    _audit(db, admin, "plugin_install", "plugin", None,
           {"plugin_id": row.id, "version": row.version,
            "signature_status": row.signature_status}, ip=_ip(request))
    db.commit()
    return _row_view(db, row, detail=True)


@router.delete("/{plugin_id}")
def uninstall_plugin(plugin_id: str, request: Request,
                     admin: models.WebUser = Depends(get_current_admin),
                     db: Session = Depends(get_db)):
    row = _get_row_or_404(db, plugin_id)
    if row.source == registry.SOURCE_BUILTIN:
        raise HTTPException(status_code=400,
                            detail="内置插件不可卸载，只能禁用")
    install_path = row.install_path
    registry.set_enabled(db, plugin_id, False)
    plugin_host.apply_state(plugin_id)
    registry.kv_purge(db, plugin_id)
    db.delete(row)
    db.commit()
    registry.invalidate_status_cache()
    if install_path:
        shutil.rmtree(Path(install_path), ignore_errors=True)
    _audit(db, admin, "plugin_uninstall", "plugin", None,
           {"plugin_id": plugin_id}, ip=_ip(request))
    db.commit()
    return {"ok": True, "id": plugin_id}
