"""插件注册表与插件自有存储区（DB 落库 + 进程内 TTL 快照热读）。

注册表是启停状态的唯一事实来源：api 与 worker 两侧都以它为准。
热读口径与 integrations.store 一致：进程内短 TTL 快照 + 写时失效，
跨进程靠 TTL 兜底收敛（最长 TTL 秒）。

兼容口径（重要）：注册表里**没有行**的插件按「启用」处理——插件
体系上线前，试点功能（TG 播报等）本来就在跑；宿主 bootstrap 会在
进程启动时为内置插件补行，补行前/未跑宿主的进程（如纯测试）保持
旧行为，不许因为没行就把存量功能关掉。显式禁用必须有一行
status != enabled。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Optional

from sqlalchemy.orm import Session

from backend import models

logger = logging.getLogger(__name__)

STATUS_ENABLED = "enabled"
STATUS_DISABLED = "disabled"
STATUS_ERROR = "error"

SOURCE_BUILTIN = "builtin"
SOURCE_UPLOAD = "upload"
SOURCE_STORE = "store"

SIGN_BUILTIN = "builtin"
SIGN_OFFICIAL = "official"
SIGN_UNSIGNED = "unsigned"

_TTL_SECONDS = 10.0
_status_lock = threading.Lock()
_status_cache: dict = {"at": 0.0, "map": {}}


class PluginStateError(RuntimeError):
    """插件状态变更被拒（如启用时验签失败）。"""


def invalidate_status_cache() -> None:
    with _status_lock:
        _status_cache["at"] = 0.0
        _status_cache["map"] = {}


def _status_map(db: Session) -> dict:
    now = time.monotonic()
    with _status_lock:
        if _status_cache["map"] and now - _status_cache["at"] < _TTL_SECONDS:
            return dict(_status_cache["map"])
    rows = db.query(models.PluginRegistry.id, models.PluginRegistry.status).all()
    mapping = {row[0]: row[1] for row in rows}
    with _status_lock:
        _status_cache["at"] = now
        _status_cache["map"] = dict(mapping)
    return mapping


def plugin_status(db: Optional[Session], plugin_id: str) -> Optional[str]:
    """插件状态；无行返回 None。db 为 None 时自开短会话。"""
    own = False
    if db is None:
        from backend.database import SessionLocal
        db = SessionLocal()
        own = True
    try:
        return _status_map(db).get(plugin_id)
    finally:
        if own:
            db.close()


def is_enabled(db: Optional[Session], plugin_id: str) -> bool:
    """热路径启停判定：无行 = 启用（兼容口径，见模块头）；异常放行。"""
    try:
        status = plugin_status(db, plugin_id)
    except Exception:  # noqa: BLE001 — 判定失败不许把存量功能误关
        return True
    return status is None or status == STATUS_ENABLED


# ---------------- 注册表 CRUD ----------------

def get_row(db: Session, plugin_id: str) -> Optional[models.PluginRegistry]:
    return (db.query(models.PluginRegistry)
            .filter(models.PluginRegistry.id == plugin_id).first())


def list_rows(db: Session) -> list:
    return (db.query(models.PluginRegistry)
            .order_by(models.PluginRegistry.id).all())


def manifest_of(row: models.PluginRegistry) -> dict:
    try:
        return json.loads(row.manifest_json or "{}")
    except (TypeError, ValueError):
        return {}


def sync_builtin(db: Session, entries: list) -> int:
    """把内置插件清单同步进注册表：新行按 default_enabled 落状态，
    存量行只更新展示信息与清单，启停状态与配置不动。返回新行数。"""
    created = 0
    for entry in entries:
        manifest = entry["manifest"]
        pid = manifest["id"]
        row = get_row(db, pid)
        if row is None:
            row = models.PluginRegistry(
                id=pid,
                name=manifest.get("name") or pid,
                version=manifest.get("version") or "",
                status=(STATUS_ENABLED if manifest.get("default_enabled", True)
                        else STATUS_DISABLED),
                runtime=manifest.get("runtime") or "inprocess",
                signature_status=SIGN_BUILTIN,
                source=SOURCE_BUILTIN,
                manifest_json=json.dumps(manifest, ensure_ascii=False),
                config_json="{}",
            )
            db.add(row)
            created += 1
        else:
            row.name = manifest.get("name") or row.name
            row.version = manifest.get("version") or row.version
            row.runtime = manifest.get("runtime") or row.runtime
            row.manifest_json = json.dumps(manifest, ensure_ascii=False)
    if created:
        db.commit()
        invalidate_status_cache()
    return created


def set_enabled(db: Session, plugin_id: str, enabled: bool) -> models.PluginRegistry:
    """启停落库。启用非内置插件前先复验已装包签名，失败置 error 并抛。"""
    row = get_row(db, plugin_id)
    if row is None:
        raise PluginStateError(f"插件未登记：{plugin_id}")
    if enabled:
        if row.source != SOURCE_BUILTIN:
            from backend.plugins import packages
            ok, reason = packages.verify_installed(row)
            if not ok:
                row.status = STATUS_ERROR
                row.last_error = f"启用验签失败：{reason}"[:500]
                db.commit()
                invalidate_status_cache()
                raise PluginStateError(f"启用验签失败：{reason}")
        row.status = STATUS_ENABLED
        row.last_error = None
    else:
        row.status = STATUS_DISABLED
    db.commit()
    invalidate_status_cache()
    return row


def record_error(db: Optional[Session], plugin_id: str, message: str) -> None:
    """插件运行错误计数（宿主错误钩子用）。失败静默，不许反噬核心。"""
    own = False
    try:
        if db is None:
            from backend.database import SessionLocal
            db = SessionLocal()
            own = True
        row = get_row(db, plugin_id)
        if row is None:
            return
        row.error_count = int(row.error_count or 0) + 1
        row.last_error = str(message)[:500]
        db.commit()
    except Exception:  # noqa: BLE001
        try:
            if db is not None:
                db.rollback()
        except Exception:  # noqa: BLE001
            pass
    finally:
        if own and db is not None:
            db.close()


# ---------------- 插件配置（按 config_spec 校验） ----------------

def get_config(db: Session, plugin_id: str) -> dict:
    """生效配置 = config_spec 默认值 ← 注册表 config_json 覆盖。"""
    row = get_row(db, plugin_id)
    if row is None:
        return {}
    manifest = manifest_of(row)
    out: dict[str, Any] = {}
    for f in manifest.get("config_spec") or []:
        if f.get("default") is not None:
            out[f["key"]] = f["default"]
    try:
        saved = json.loads(row.config_json or "{}")
    except (TypeError, ValueError):
        saved = {}
    if isinstance(saved, dict):
        out.update(saved)
    return out


def save_config(db: Session, plugin_id: str, values: dict) -> dict:
    """按 config_spec 校验并保存配置；secret 传 ****** 表示不改。"""
    row = get_row(db, plugin_id)
    if row is None:
        raise PluginStateError(f"插件未登记：{plugin_id}")
    manifest = manifest_of(row)
    spec = {f["key"]: f for f in manifest.get("config_spec") or []}
    try:
        current = json.loads(row.config_json or "{}")
    except (TypeError, ValueError):
        current = {}
    if not isinstance(current, dict):
        current = {}
    for key, value in (values or {}).items():
        f = spec.get(key)
        if f is None:
            raise PluginStateError(f"未知配置项：{key}")
        ftype = f.get("type") or "str"
        if ftype == "secret" and value == "******":
            continue
        if ftype == "bool":
            if not isinstance(value, bool):
                raise PluginStateError(f"配置项 {key} 须为布尔")
            current[key] = value
        elif ftype == "int":
            try:
                current[key] = int(value)
            except (TypeError, ValueError):
                raise PluginStateError(f"配置项 {key} 须为整数")
        elif ftype == "select":
            if str(value) not in [str(o) for o in f.get("options") or []]:
                raise PluginStateError(f"配置项 {key} 取值不在候选内")
            current[key] = str(value)
        else:
            current[key] = "" if value is None else str(value)
    row.config_json = json.dumps(current, ensure_ascii=False)
    db.commit()
    return get_config(db, plugin_id)


# ---------------- 插件自有存储区（KV，与核心表物理隔离） ----------------

def kv_get(db: Session, plugin_id: str, key: str, default=None):
    row = (db.query(models.PluginKV)
           .filter(models.PluginKV.plugin_id == plugin_id,
                   models.PluginKV.key == key).first())
    if row is None:
        return default
    try:
        return json.loads(row.value or "null")
    except (TypeError, ValueError):
        return default


def kv_set(db: Session, plugin_id: str, key: str, value) -> None:
    row = (db.query(models.PluginKV)
           .filter(models.PluginKV.plugin_id == plugin_id,
                   models.PluginKV.key == key).first())
    text = json.dumps(value, ensure_ascii=False)
    if row is None:
        db.add(models.PluginKV(plugin_id=plugin_id, key=key, value=text))
    else:
        row.value = text
    db.commit()


def kv_purge(db: Session, plugin_id: str) -> int:
    n = (db.query(models.PluginKV)
         .filter(models.PluginKV.plugin_id == plugin_id).delete())
    db.commit()
    return int(n or 0)
