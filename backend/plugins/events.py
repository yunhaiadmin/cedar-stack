"""插件事件通道（契约二：收事件）。

事件目录版本化、只增不改语义；payload 只带 id 与摘要字段（可序列化
dict），插件要详情按 id 走自己的查询回查，避免事件体变成隐形数据
通道。投递语义：进程内同步分发、至少一次、插件侧幂等；单个插件
处理失败只记它自己的错误计数，绝不回滚/阻塞核心调用方——publish
永不抛给调用方。

进程内分发时，发布方若传入 session（其业务事务的会话），经
EventContext.session 透传给处理方：处理方在同一事务里落自己的
入队行、随发布方一起提交（与旧直调口径逐字一致）；子进程运行时
（三期）session 恒为 None，处理方自开会话。
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

#: 事件目录（只增不改）：新增事件先在此登记。
EVENT_TYPES = frozenset({
    "item.added", "item.enriched", "item.removed",
    "playback.started", "playback.stopped",
    "seek.created", "seek.fulfilled",
    "ticket.created", "ticket.replied",
    "transfer.terminal",
    "user.registered", "subscription.changed", "scan.completed",
})


class EventContext:
    """一次投递的上下文（非 payload 本体，属传输层）。"""

    __slots__ = ("plugin_id", "event_type", "session")

    def __init__(self, plugin_id: str, event_type: str, session=None):
        self.plugin_id = plugin_id
        self.event_type = event_type
        #: 发布方业务会话（进程内运行时透传；无则 None，处理方自开）
        self.session = session


Handler = Callable[[dict, EventContext], Any]


class EventBus:
    def __init__(self) -> None:
        self._subs: dict[str, list[tuple[str, Handler]]] = {}
        self._lock = threading.Lock()
        self._enabled_checker: Optional[Callable[[str], bool]] = None
        self._error_hook: Optional[Callable[[str, str, Exception], None]] = None

    # 宿主注入：启停判定与错误计数（避免与 registry/host 循环导入）
    def set_enabled_checker(self, fn) -> None:
        self._enabled_checker = fn

    def set_error_hook(self, fn) -> None:
        self._error_hook = fn

    def subscribe(self, plugin_id: str, event_type: str,
                  handler: Handler) -> None:
        if event_type not in EVENT_TYPES:
            raise ValueError(f"未登记的事件类型：{event_type}")
        with self._lock:
            entries = self._subs.setdefault(event_type, [])
            for pid, existing in entries:
                if pid == plugin_id and existing is handler:
                    return
            entries.append((plugin_id, handler))

    def unsubscribe_plugin(self, plugin_id: str) -> None:
        with self._lock:
            for event_type in list(self._subs):
                kept = [(p, h) for p, h in self._subs[event_type]
                        if p != plugin_id]
                if kept:
                    self._subs[event_type] = kept
                else:
                    self._subs.pop(event_type, None)

    def has_subscribers(self, event_type: str) -> bool:
        return bool(self._subs.get(event_type))

    def subscriptions(self) -> dict:
        with self._lock:
            return {et: [pid for pid, _ in entries]
                    for et, entries in self._subs.items() if entries}

    def publish(self, event_type: str, payload: Optional[dict] = None,
                session=None) -> int:
        """分发一次事件，返回实际投递到的处理方数量。永不抛。"""
        if event_type not in EVENT_TYPES:
            logger.warning("插件事件未登记，忽略发布：%s", event_type)
            return 0
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            logger.warning("插件事件 payload 必须是 dict：%s", event_type)
            return 0
        with self._lock:
            handlers = list(self._subs.get(event_type, ()))
        delivered = 0
        for plugin_id, handler in handlers:
            if self._enabled_checker is not None:
                try:
                    if not self._enabled_checker(plugin_id):
                        continue
                except Exception:  # noqa: BLE001 — 判定失败按放行处理
                    pass
            try:
                handler(payload, EventContext(plugin_id, event_type, session))
                delivered += 1
            except Exception as exc:  # noqa: BLE001 — 插件失败不拖累核心
                logger.warning(
                    "插件事件处理失败 plugin=%s event=%s: %s",
                    plugin_id, event_type, exc)
                if self._error_hook is not None:
                    try:
                        self._error_hook(plugin_id, event_type, exc)
                    except Exception:  # noqa: BLE001
                        pass
        return delivered


#: 进程内单例（api/worker 各一份，与进程内运行时口径一致）
bus = EventBus()


def _lazy_load_subscribers(event_type: str) -> None:
    try:
        from backend.plugins import host

        host.ensure_event_subscribers(event_type)
    except Exception:  # noqa: BLE001 - 懒加载失败不许拖垮发布方主链路
        logger.warning("事件订阅者懒加载失败 type=%s", event_type, exc_info=True)


def publish(event_type: str, payload: Optional[dict] = None,
            session=None) -> int:
    """核心侧发布入口：永不抛，失败只记日志、返回 0。"""
    try:
        # 发布点所在进程若从未跑过宿主装配（如某些独立入口/脚本），
        # 无订阅者时按需装配内置订阅者，与生产装配后行为一致；
        # 已装配时这里只是一次字典查询，开销可忽略。
        if not bus.has_subscribers(event_type):
            _lazy_load_subscribers(event_type)
        return bus.publish(event_type, payload, session=session)
    except Exception:  # noqa: BLE001
        logger.warning("插件事件发布异常 event=%s", event_type, exc_info=True)
        return 0
