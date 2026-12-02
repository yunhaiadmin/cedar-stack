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

from backend import go_biz, models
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
        "data_scope": manifest.get("data_scope") or [],
        "installed_at": row.installed_at.isoformat()
        if row.installed_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }
    if detail:
        view["config_spec"] = manifest.get("config_spec") or []
        view["config"] = _config_view(db, row)
        view["install_path"] = row.install_path
        view["pending_counts"] = registry.pending_counts(db, row.id)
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
                 db: Session = Depends(get_db), request: Request = None):
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    rows = registry.list_rows(db)
    return {"plugins": [_row_view(db, row) for row in rows]}


@router.get("/{plugin_id}")
def get_plugin(plugin_id: str,
               admin: models.WebUser = Depends(get_current_admin),
               db: Session = Depends(get_db), request: Request = None):
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    row = _get_row_or_404(db, plugin_id)
    return _row_view(db, row, detail=True)


@router.post("/{plugin_id}/enable")
def enable_plugin(plugin_id: str, request: Request,
                  admin: models.WebUser = Depends(get_current_admin),
                  db: Session = Depends(get_db)):
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, admin, db, face="admin")
    if _fwd is not None:
        return _fwd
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
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    _get_row_or_404(db, plugin_id)
    try:
        row = registry.set_enabled(db, plugin_id, False)
    except registry.PluginStateError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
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
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, admin, db, face="admin")
    if _fwd is not None:
        return _fwd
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
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, admin, db, face="admin")
    if _fwd is not None:
        return _fwd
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
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    row = _get_row_or_404(db, plugin_id)
    if row.source == registry.SOURCE_BUILTIN:
        # 内置卸载 = 墓碑（design-4 第四节）：置 uninstalled、清配置
        # 与 KV、业务数据默认保留；sync_builtin 不复活，可一键重装。
        registry.mark_uninstalled(db, plugin_id)
        plugin_host.apply_state(plugin_id)
        _audit(db, admin, "plugin_uninstall", "plugin", None,
               {"plugin_id": plugin_id, "source": "builtin",
                "tombstone": True}, ip=_ip(request))
        db.commit()
        return {"ok": True, "id": plugin_id,
                "status": registry.STATUS_UNINSTALLED}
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
    return {"ok": True, "id": plugin_id,
            "status": registry.STATUS_UNINSTALLED}


@router.post("/{plugin_id}/reinstall")
def reinstall_plugin(plugin_id: str, request: Request,
                     admin: models.WebUser = Depends(get_current_admin),
                     db: Session = Depends(get_db)):
    """内置插件重装：墓碑转正（当前版本清单 + 出厂配置），热生效。"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    _get_row_or_404(db, plugin_id)
    try:
        row = registry.reinstall(db, plugin_id)
    except registry.PluginStateError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    plugin_host.apply_state(plugin_id)
    _audit(db, admin, "plugin_reinstall", "plugin", None,
           {"plugin_id": plugin_id, "version": row.version},
           ip=_ip(request))
    db.commit()
    return _row_view(db, row, detail=True)


@router.get("/{plugin_id}/purge-preview")
def purge_preview(plugin_id: str,
                  admin: models.WebUser = Depends(get_current_admin),
                  db: Session = Depends(get_db), request: Request = None):
    """卸载可选清理的预览：data_scope 内各表当前行数。"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    row = _get_row_or_404(db, plugin_id)
    try:
        tables = registry.purge_preview(db, plugin_id)
    except registry.PluginStateError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"plugin_id": plugin_id,
            "data_scope": registry.data_scope_of(row),
            "tables": tables, "total": sum(tables.values())}


@router.post("/{plugin_id}/purge-data")
def purge_data(plugin_id: str, request: Request,
               payload: dict = Body(...),
               admin: models.WebUser = Depends(get_current_admin),
               db: Session = Depends(get_db)):
    """受控清理业务数据：独立端点、独立审计；须传 confirm_id
    与插件 id 一致（管理端输入复核），只删 data_scope 声明的表。"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    _get_row_or_404(db, plugin_id)
    try:
        deleted = registry.purge_data(
            db, plugin_id,
            confirm_id=str((payload or {}).get("confirm_id") or ""))
    except registry.PluginStateError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    _audit(db, admin, "plugin_purge_data", "plugin", None,
           {"plugin_id": plugin_id, "tables": deleted}, ip=_ip(request))
    db.commit()
    return {"ok": True, "plugin_id": plugin_id, "tables": deleted}
