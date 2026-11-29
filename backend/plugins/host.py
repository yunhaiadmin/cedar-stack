"""插件宿主（进程内运行时）：装载、注册、四类契约的分发与门面。

四类契约在这里落地，全部按消息边界：
- routes：插件 handler 收 dict 请求、回 (status, dict)；宿主分发入口
  先查注册表状态，未启用/未登记一律 404（路由常驻、按状态断流，不
  动态卸 FastAPI router）。
- events：插件经 ctx.on 订阅事件总线；禁用时宿主退订。
- metadata：插件经 ctx.metadata_provider 登记数据源；宿主门面
  metadata_search/metadata_fetch 按启停门控 + 连续失败熔断。
- tasks：插件经 ctx.every 登记周期任务到统一调度器；禁用时注销。

启停热生效：apply_state 在状态变更后调用——启用先清旧注册再重新
register（幂等），禁用清注册（事件/任务立即断，路由/元数据靠分发
时查状态断流）。全程不重启进程、不动核心路由。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Optional

from sqlalchemy.orm import Session

from backend.plugins import registry
from backend.plugins.core_api import CoreFacade
from backend.plugins.events import bus as event_bus
from backend.plugins.scheduler import scheduler as plugin_scheduler

logger = logging.getLogger(__name__)

_META_BREAKER_THRESHOLD = 3
_META_BREAKER_COOLDOWN = 300.0


class PluginContext:
    """插件注册时拿到的唯一宿主接口（消息边界的进程内形态）。"""

    def __init__(self, host: "PluginHost", plugin_id: str):
        self._host = host
        self.plugin_id = plugin_id
        self.logger = logging.getLogger(f"plugin.{plugin_id}")
        #: core_api 门面（契约 1.1）：碰核心能力只许走这里
        self.core = CoreFacade(plugin_id)

    # 契约一：加接口。handler(request: dict) -> (status:int, body:dict)
    def route(self, method: str, path: str, handler: Callable, *,
              scope: str = "user") -> None:
        self._host._add_route(self.plugin_id, scope, method, path, handler)

    # 契约二：收事件。handler(payload: dict, ctx)
    def on(self, event_type: str, handler: Callable) -> None:
        self._host._add_event_handler(self.plugin_id, event_type, handler)

    # 契约三：补元数据。provider 须有 source_id 与 search/fetch 方法。
    def metadata_provider(self, provider) -> None:
        self._host._add_metadata_provider(self.plugin_id, provider)

    # 契约四：计划任务。fn() 无参，宿主统一调度触发。
    def every(self, task_id: str, interval_seconds: float,
              fn: Callable[[], None]) -> None:
        self._host._add_task(self.plugin_id, task_id, interval_seconds, fn)

    # 插件自有存储区（与核心表隔离）
    def kv_get(self, db: Session, key: str, default=None):
        return registry.kv_get(db, self.plugin_id, key, default)

    def kv_set(self, db: Session, key: str, value) -> None:
        registry.kv_set(db, self.plugin_id, key, value)

    # 插件配置（按 manifest config_spec 落注册表）
    def config(self, db: Session) -> dict:
        return registry.get_config(db, self.plugin_id)

    def is_enabled(self, db: Optional[Session] = None) -> bool:
        return registry.is_enabled(db, self.plugin_id)


class _MetaState:
    __slots__ = ("failures", "open_until")

    def __init__(self):
        self.failures = 0
        self.open_until = 0.0


class PluginHost:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._routes: dict[tuple, Callable] = {}
        # 带 {param} 段的模式路由（批 1 工单 tickets/{id} 类端点需要）：
        # (plugin_id, scope, method, 分段元组) -> handler；精确匹配优先。
        self._pattern_routes: dict[tuple, Callable] = {}
        self._metadata: dict[str, tuple[str, Any]] = {}
        self._meta_state: dict[str, _MetaState] = {}
        self._registered: set[str] = set()
        self._bootstrapped = False
        event_bus.set_enabled_checker(
            lambda pid: registry.is_enabled(None, pid))
        event_bus.set_error_hook(self._on_component_error)
        plugin_scheduler.set_enabled_checker(
            lambda pid: registry.is_enabled(None, pid))
        plugin_scheduler.set_error_hook(self._on_component_error)

    # ---------------- 错误计数 ----------------
    def _on_component_error(self, plugin_id: str, component: str,
                            exc: Exception) -> None:
        registry.record_error(None, plugin_id, f"{component}: {exc}")

    # ---------------- 注册收集（register(ctx) 期间调用） ----------------
    def _add_route(self, plugin_id, scope, method, path, handler) -> None:
        cleaned = path.strip("/")
        segments = tuple(cleaned.split("/")) if cleaned else ()
        if any(s.startswith("{") and s.endswith("}") for s in segments):
            key = (plugin_id, scope, method.upper(), segments)
            with self._lock:
                self._pattern_routes[key] = handler
            return
        key = (plugin_id, scope, method.upper(), cleaned)
        with self._lock:
            self._routes[key] = handler

    def _find_route(self, plugin_id, scope, method, subpath):
        """先精确匹配，再 {param} 模式匹配；返回 (handler, params)。"""
        cleaned = (subpath or "").strip("/")
        key = (plugin_id, scope, method.upper(), cleaned)
        with self._lock:
            handler = self._routes.get(key)
            patterns = list(self._pattern_routes.items())
        if handler is not None:
            return handler, {}
        segments = tuple(cleaned.split("/")) if cleaned else ()
        for (pid, p_scope, p_method, p_segments), p_handler in patterns:
            if (pid, p_scope, p_method) != (plugin_id, scope, method.upper()):
                continue
            if len(p_segments) != len(segments):
                continue
            params: dict = {}
            matched = True
            for want, got in zip(p_segments, segments):
                if want.startswith("{") and want.endswith("}"):
                    params[want[1:-1]] = got
                elif want != got:
                    matched = False
                    break
            if matched:
                return p_handler, params
        return None, {}

    def _add_event_handler(self, plugin_id, event_type, handler) -> None:
        event_bus.subscribe(plugin_id, event_type, handler)

    def _add_metadata_provider(self, plugin_id, provider) -> None:
        source_id = str(getattr(provider, "source_id", "") or "")
        if not source_id:
            raise ValueError("元数据 provider 缺少 source_id")
        with self._lock:
            self._metadata[source_id] = (plugin_id, provider)

    def _add_task(self, plugin_id, task_id, interval_seconds, fn) -> None:
        plugin_scheduler.register(plugin_id, task_id, interval_seconds, fn)

    def _clear_plugin(self, plugin_id: str) -> None:
        with self._lock:
            self._routes = {k: v for k, v in self._routes.items()
                            if k[0] != plugin_id}
            self._pattern_routes = {k: v for k, v in
                                    self._pattern_routes.items()
                                    if k[0] != plugin_id}
            self._metadata = {k: v for k, v in self._metadata.items()
                              if v[0] != plugin_id}
            self._meta_state = {k: v for k, v in self._meta_state.items()
                                if self._metadata.get(k, (plugin_id,))[0] != plugin_id}
        event_bus.unsubscribe_plugin(plugin_id)
        plugin_scheduler.unregister_plugin(plugin_id)

    # ---------------- 装载 ----------------
    def _register_plugin(self, plugin_id: str, register_fn: Callable) -> None:
        self._clear_plugin(plugin_id)
        ctx = PluginContext(self, plugin_id)
        register_fn(ctx)
        with self._lock:
            self._registered.add(plugin_id)

    def apply_state(self, plugin_id: str) -> None:
        """状态变更后调用：启用→（重新）注册四类能力；禁用/错误→全断。"""
        if not registry.is_enabled(None, plugin_id):
            self._clear_plugin(plugin_id)
            with self._lock:
                self._registered.discard(plugin_id)
            return
        self._load_one(plugin_id)

    def _load_one(self, plugin_id: str) -> bool:
        from backend.plugins.builtin import BUILTIN_MODULES
        try:
            if plugin_id in BUILTIN_MODULES:
                module = BUILTIN_MODULES[plugin_id]()
                self._register_plugin(plugin_id, module.register)
                return True
            from backend.database import SessionLocal
            db = SessionLocal()
            try:
                row = registry.get_row(db, plugin_id)
            finally:
                db.close()
            if row is None or not row.install_path:
                return False
            from backend.plugins import packages
            module = packages.load_installed_module(row)
            self._register_plugin(plugin_id, module.register)
            return True
        except Exception:  # noqa: BLE001 — 单个插件装载失败不拖累宿主
            logger.warning("插件装载失败 plugin=%s", plugin_id, exc_info=True)
            registry.record_error(None, plugin_id, "装载失败")
            return False

    def bootstrap(self, db: Optional[Session] = None, *,
                  start_tasks: bool = True) -> dict:
        """进程启动装配：同步内置插件登记 → 装载全部启用插件 → 起调度器。
        幂等；失败只记日志，绝不让宿主装配拖垮进程启动。"""
        result = {"synced": 0, "loaded": []}
        if self._bootstrapped:
            return result
        own = False
        try:
            if db is None:
                from backend.database import SessionLocal
                db = SessionLocal()
                own = True
            from backend.plugins.builtin import BUILTIN_MANIFESTS
            result["synced"] = registry.sync_builtin(db, BUILTIN_MANIFESTS)
            rows = registry.list_rows(db)
            for row in rows:
                if row.status == registry.STATUS_ENABLED:
                    if self._load_one(row.id):
                        result["loaded"].append(row.id)
            if start_tasks:
                plugin_scheduler.start()
            self._bootstrapped = True
        except Exception:  # noqa: BLE001
            logger.warning("插件宿主 bootstrap 失败", exc_info=True)
        finally:
            if own and db is not None:
                db.close()
        return result

    # ---------------- 契约一：路由分发 ----------------
    def dispatch(self, db: Session, plugin_id: str, scope: str, method: str,
                 subpath: str, query: Optional[dict] = None,
                 body: Optional[dict] = None,
                 user_info: Optional[dict] = None) -> tuple:
        """分发一条插件路由请求。未登记/未启用/无此路由一律 404。"""
        if not registry.is_enabled(db, plugin_id):
            return 404, {"detail": "插件未启用"}
        handler, params = self._find_route(
            plugin_id, scope, method.upper(), subpath)
        if handler is None and plugin_id not in self._registered_snapshot():
            # 已启用但本进程还没装载（如 api 进程未跑 bootstrap）：补装一次
            if self._load_one(plugin_id):
                handler, params = self._find_route(
                    plugin_id, scope, method.upper(), subpath)
        if handler is None:
            return 404, {"detail": "插件路由不存在"}
        request = {
            "plugin_id": plugin_id, "scope": scope, "method": method.upper(),
            "path": (subpath or "").strip("/"), "query": query or {},
            "body": body, "user": user_info or {}, "params": params,
        }
        try:
            status, payload = handler(request)
            if not isinstance(payload, dict):
                payload = {"data": payload}
            return int(status), payload
        except Exception as exc:  # noqa: BLE001 — 插件接口失败只记自己账
            logger.warning("插件路由异常 plugin=%s path=%s: %s",
                           plugin_id, subpath, exc)
            registry.record_error(db, plugin_id, f"route {subpath}: {exc}")
            return 500, {"detail": "插件内部错误"}

    def _registered_snapshot(self) -> set:
        with self._lock:
            return set(self._registered)

    # ---------------- 契约三：元数据门面 ----------------
    def _meta_gate(self, source_id: str) -> Optional[Any]:
        with self._lock:
            entry = self._metadata.get(source_id)
        if entry is None:
            ensure_metadata_source(source_id)
            with self._lock:
                entry = self._metadata.get(source_id)
        if entry is None:
            return None
        plugin_id, provider = entry
        if not registry.is_enabled(None, plugin_id):
            return None
        state = self._meta_state.setdefault(source_id, _MetaState())
        if state.open_until > time.monotonic():
            return None
        return provider

    def _meta_done(self, source_id: str, ok: bool, exc: Optional[Exception],
                   plugin_id: str) -> None:
        state = self._meta_state.setdefault(source_id, _MetaState())
        if ok:
            state.failures = 0
            return
        state.failures += 1
        if state.failures >= _META_BREAKER_THRESHOLD:
            state.open_until = time.monotonic() + _META_BREAKER_COOLDOWN
            state.failures = 0
        if exc is not None:
            registry.record_error(None, plugin_id, f"metadata: {exc}")

    def metadata_search(self, source_id: str, title: str, year=None,
                        kind: str = "") -> Optional[list]:
        """元数据检索门面：来源未登记/所属插件禁用/熔断中返回 None。"""
        provider = self._meta_gate(source_id)
        if provider is None:
            return None
        plugin_id = self._metadata[source_id][0]
        try:
            result = provider.search(title, year, kind)
            self._meta_done(source_id, True, None, plugin_id)
            return result
        except Exception as exc:  # noqa: BLE001
            logger.warning("插件元数据 search 失败 source=%s: %s",
                           source_id, exc)
            self._meta_done(source_id, False, exc, plugin_id)
            return None

    def metadata_fetch(self, source_id: str, external_id: str):
        provider = self._meta_gate(source_id)
        if provider is None:
            return None
        plugin_id = self._metadata[source_id][0]
        try:
            result = provider.fetch(external_id)
            self._meta_done(source_id, True, None, plugin_id)
            return result
        except Exception as exc:  # noqa: BLE001
            logger.warning("插件元数据 fetch 失败 source=%s: %s",
                           source_id, exc)
            self._meta_done(source_id, False, exc, plugin_id)
            return None

    def metadata_sources(self) -> dict:
        with self._lock:
            return {sid: pid for sid, (pid, _) in self._metadata.items()}

    # ---------------- 测试/运维 ----------------
    def reset_for_tests(self) -> None:
        with self._lock:
            self._routes.clear()
            self._pattern_routes.clear()
            self._metadata.clear()
            self._meta_state.clear()
            self._registered.clear()
        self._bootstrapped = False


#: 进程内单例
def ensure_event_subscribers(event_type: str) -> None:
    """publish 时兜底：装配声明了 events 能力的内置插件（未禁用的）。

    未跑过装配的进程（独立入口/脚本/测试）用到时按需装配，行为与生产
    装配后一致；已装配的插件直接跳过，重复调用开销可忽略。"""
    from backend.plugins.builtin import BUILTIN_MANIFESTS

    for entry in BUILTIN_MANIFESTS:
        manifest = entry["manifest"]
        pid = manifest["id"]
        if "events" not in (manifest.get("capabilities") or []):
            continue
        if pid in host._registered:
            continue
        try:
            if registry.is_enabled(None, pid):
                host._load_one(pid)
        except Exception:  # noqa: BLE001
            logger.warning("事件订阅者懒装配失败 plugin=%s", pid, exc_info=True)


def ensure_metadata_source(source_id: str) -> None:
    """元数据门面兜底：装配声明了 metadata 能力的内置插件（未禁用的）。"""
    from backend.plugins.builtin import BUILTIN_MANIFESTS

    for entry in BUILTIN_MANIFESTS:
        manifest = entry["manifest"]
        pid = manifest["id"]
        if "metadata" not in (manifest.get("capabilities") or []):
            continue
        if pid in host._registered:
            continue
        try:
            if registry.is_enabled(None, pid):
                host._load_one(pid)
        except Exception:  # noqa: BLE001
            logger.warning("元数据提供方懒装配失败 plugin=%s", pid, exc_info=True)


host = PluginHost()
