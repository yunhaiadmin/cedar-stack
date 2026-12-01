"""插件注册表与插件自有存储区（DB 落库 + 进程内 TTL 快照热读）。

注册表是启停状态的唯一事实来源：api 与 worker 两侧都以它为准。
热读口径与 integrations.store 一致：进程内短 TTL 快照 + 写时失效，
跨进程靠 TTL 兜底收敛（最长 TTL 秒）。

兼容口径（重要）：注册表里**没有行**的插件，仅当 id 在内置清单
内时按「启用」处理——插件体系上线前，试点功能（TG 播报等）本来
就在跑；宿主 bootstrap 会在进程启动时为内置插件补行，补行前/未跑
宿主的进程（如纯测试）保持旧行为，不许因为没行就把存量功能关掉。
批 0 收口：无行且不在内置清单的 id（已删行的包插件、未知 id）一律
按未启用——否则包插件删行卸载后，其他进程会按无行放行（design-4
第四节）。显式禁用必须有一行 status != enabled。

卸载口径（批 0）：内置插件卸载不删行，置墓碑状态 uninstalled
（sync_builtin 不复活、跨进程不放行），重装走 reinstall 以当前
版本清单 + 出厂配置回归；包插件维持删行口径。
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
STATUS_UNINSTALLED = "uninstalled"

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


def _builtin_ids() -> frozenset:
    try:
        from backend.plugins.builtin import BUILTIN_MANIFESTS

        return frozenset(e["manifest"]["id"] for e in BUILTIN_MANIFESTS)
    except Exception:  # noqa: BLE001 — 清单读不到时按空集（无行全关）
        return frozenset()


def is_enabled(db: Optional[Session], plugin_id: str) -> bool:
    """热路径启停判定：有行看 status；无行仅内置清单 id 按启用
    （兼容口径，见模块头），其余一律未启用；异常放行。"""
    try:
        status = plugin_status(db, plugin_id)
    except Exception:  # noqa: BLE001 — 判定失败不许把存量功能误关
        return True
    if status is not None:
        return status == STATUS_ENABLED
    return plugin_id in _builtin_ids()


#: 求片插件 id（批 3 正式登记为内置插件；批 2 起核心侧消费面
#: 先行按此 id 做状态感知，见 plugin_face_enabled）。
SEEK_CENTER_PLUGIN_ID = "aetrix.seek-center"


def plugin_face_enabled(db: Optional[Session], plugin_id: str) -> bool:
    """核心侧消费面的插件状态感知（插件化批 2 / design-4 S12/S13/
    S15）：给尚未登记为插件的存量功能面（首页求片格、想看商店
    面、TG 求片命令等）预备的启停判据。

    与 is_enabled 的区别只在「无行」：is_enabled 对未进内置清单
    的 id 按未启用（防包插件删行复活）；消费面在插件正式登记前
    注册表里根本没有行，用 is_enabled 会把存量功能误关。故消费
    面口径为：有行看 status（enabled 才开，disabled/uninstalled/
    error 都算关），无行一律开，判定异常放行。插件正式登记后
    必然有行，两种口径对该 id 完全等价。"""
    try:
        status = plugin_status(db, plugin_id)
    except Exception:  # noqa: BLE001 — 判定失败不许把存量功能误关
        return True
    if status is None:
        return True
    return status == STATUS_ENABLED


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
            # 存量行只更新展示信息：启停状态与配置一律不动。墓碑行
            # （status=uninstalled）同理——版本升级只刷新展示版本，
            # 绝不自动装回，装回必须管理员显式 reinstall。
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
    if row.status == STATUS_UNINSTALLED:
        raise PluginStateError(f"插件已卸载，请先重新安装：{plugin_id}")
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


# ---------------- 生命周期补全（批 0）：墓碑卸载 / 重装 / 数据清理 ----------------

def mark_uninstalled(db: Session, plugin_id: str) -> models.PluginRegistry:
    """内置插件卸载：置墓碑（不删行，防 sync_builtin 复活与无行
    放行），清配置（config_json 置空）与插件 KV；业务数据不动。"""
    row = get_row(db, plugin_id)
    if row is None:
        raise PluginStateError(f"插件未登记：{plugin_id}")
    if row.source != SOURCE_BUILTIN:
        raise PluginStateError("仅内置插件走墓碑卸载，包插件请走删行卸载")
    row.status = STATUS_UNINSTALLED
    row.config_json = "{}"
    row.error_count = 0
    row.last_error = None
    db.commit()
    invalidate_status_cache()
    kv_purge(db, plugin_id)
    return row


def reinstall(db: Session, plugin_id: str) -> models.PluginRegistry:
    """内置插件重装：墓碑行转正——以当前代码版本的内置清单重新
    登记，状态按 default_enabled 落，配置保持空（= 出厂默认），
    KV 已在卸载时清掉、不恢复。"""
    row = get_row(db, plugin_id)
    if row is None:
        raise PluginStateError(f"插件未登记：{plugin_id}")
    if row.source != SOURCE_BUILTIN:
        raise PluginStateError("签名包插件请重新上传安装包重装")
    if row.status != STATUS_UNINSTALLED:
        raise PluginStateError(f"插件未处于已卸载状态：{plugin_id}")
    from backend.plugins.builtin import BUILTIN_MANIFESTS

    entry = next((e for e in BUILTIN_MANIFESTS
                  if e["manifest"]["id"] == plugin_id), None)
    if entry is None:
        raise PluginStateError(f"内置清单里已无此插件，无法重装：{plugin_id}")
    manifest = entry["manifest"]
    row.name = manifest.get("name") or row.name
    row.version = manifest.get("version") or row.version
    row.runtime = manifest.get("runtime") or row.runtime
    row.signature_status = SIGN_BUILTIN
    row.manifest_json = json.dumps(manifest, ensure_ascii=False)
    row.status = (STATUS_ENABLED if manifest.get("default_enabled", True)
                  else STATUS_DISABLED)
    row.config_json = "{}"
    row.error_count = 0
    row.last_error = None
    row.install_path = None
    db.commit()
    invalidate_status_cache()
    return row


def data_scope_of(row: models.PluginRegistry) -> list:
    """插件声明的业务数据表归属（卸载可选清理的白名单）。"""
    scope = manifest_of(row).get("data_scope") or []
    return [str(t) for t in scope if isinstance(t, str) and t]


def _table_for(name: str):
    from backend.database import Base

    table = Base.metadata.tables.get(name)
    if table is None:
        try:  # emby 侧模型同 Base，未导入时补导入再查一次
            import backend.emby_server.models  # noqa: F401
            table = Base.metadata.tables.get(name)
        except Exception:  # noqa: BLE001
            table = None
    return table


def purge_preview(db: Session, plugin_id: str) -> dict:
    """可选清理预览：data_scope 内各表当前行数（不删任何数据）。"""
    row = get_row(db, plugin_id)
    if row is None:
        raise PluginStateError(f"插件未登记：{plugin_id}")
    from sqlalchemy import func, select

    out: dict[str, int] = {}
    for name in data_scope_of(row):
        table = _table_for(name)
        if table is None:
            raise PluginStateError(f"业务数据表不存在：{name}")
        out[name] = int(
            db.execute(select(func.count()).select_from(table)).scalar()
            or 0)
    return out


def _purge_delete_order(tables: list) -> list:
    """按 FK 依赖推导 purge 的删除序（DV-45）。

    data_scope 声明序与表间 FK 依赖无关：父表排在子表前面时按声明
    序删会撞外键（如 ticket_messages.ticket_id → tickets.id，工单
    插件声明的正是父表在前）。规则：持有外键的子表先于其引用的
    父表删除；无依赖关系的表保持声明序；FK 成环时环内不存在安全
    序，退回声明序。Go 侧 internal/plugins 同规则同步实现。
    """
    names = [t.name for t in tables]
    in_scope = set(names)
    children: dict[str, set] = {name: set() for name in names}
    for table in tables:
        for fk in table.foreign_keys:
            parent = fk.column.table.name
            if parent in in_scope and parent != table.name:
                children[parent].add(table.name)
    order: list[str] = []
    pending = list(names)
    while pending:
        pending_set = set(pending)
        for name in pending:
            if not children[name] & pending_set:
                order.append(name)
                pending.remove(name)
                break
        else:
            order.extend(pending)
            break
    return order


def purge_data(db: Session, plugin_id: str, *,
               confirm_id: str) -> dict:
    """受控清理业务数据：只删 data_scope 声明内的表，须管理员输入
    插件 id 复核；启用中的插件先禁用/卸载才许清。返回逐表删除行数。"""
    row = get_row(db, plugin_id)
    if row is None:
        raise PluginStateError(f"插件未登记：{plugin_id}")
    scope = data_scope_of(row)
    if not scope:
        raise PluginStateError("该插件未声明业务数据范围（data_scope）")
    if row.status == STATUS_ENABLED:
        raise PluginStateError("插件启用中，先禁用或卸载再清理业务数据")
    if (confirm_id or "") != plugin_id:
        raise PluginStateError("复核 id 不一致，已取消清理")
    tables: dict[str, Any] = {}
    for name in scope:
        table = _table_for(name)
        if table is None:
            raise PluginStateError(f"业务数据表不存在：{name}")
        tables[name] = table
    deleted: dict[str, int] = {}
    for name in _purge_delete_order([tables[n] for n in scope]):
        result = db.execute(tables[name].delete())
        deleted[name] = int(result.rowcount or 0)
    db.commit()
    return deleted


def pending_counts(db: Session, plugin_id: str) -> dict:
    """插件待办计数（管理端禁用确认框展示，如未结工单数）：内置
    模块可选实现 pending_counts(db) -> dict[str, int]；没有/失败
    一律返回 {}，展示字段不许反噬主流程。"""
    try:
        from backend.plugins.builtin import BUILTIN_MODULES

        loader = BUILTIN_MODULES.get(plugin_id)
        if loader is None:
            return {}
        fn = getattr(loader(), "pending_counts", None)
        if fn is None:
            return {}
        out = fn(db) or {}
        return {str(k): int(v) for k, v in out.items()}
    except Exception:  # noqa: BLE001
        return {}
