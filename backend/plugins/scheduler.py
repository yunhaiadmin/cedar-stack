"""插件计划任务调度（契约四：注册计划任务）。

核心统一托管触发：插件只登记（interval 秒数 + 入口函数），调度器
负责到点调用、防重入、失败计数。任务的启停跟随插件启停：禁用时
宿主注销其全部任务，且每次触发前再查一次注册表状态（跨进程写入
靠 TTL 收敛），双保险保证「禁用即不再跑」。

一期只支持 interval 触发器；cron 触发器在契约里预留，二期补。
入口函数签名 fn() —— 无参、返回值忽略；插件自开会话，属消息边界。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Callable, Optional

logger = logging.getLogger(__name__)


class _Task:
    __slots__ = ("plugin_id", "task_id", "interval", "fn", "next_run",
                 "running")

    def __init__(self, plugin_id, task_id, interval, fn, next_run):
        self.plugin_id = plugin_id
        self.task_id = task_id
        self.interval = interval
        self.fn = fn
        self.next_run = next_run
        self.running = False


class PluginScheduler:
    def __init__(self) -> None:
        self._tasks: dict[tuple[str, str], _Task] = {}
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._enabled_checker: Optional[Callable[[str], bool]] = None
        self._error_hook: Optional[Callable[[str, str, Exception], None]] = None

    def set_enabled_checker(self, fn) -> None:
        self._enabled_checker = fn

    def set_error_hook(self, fn) -> None:
        self._error_hook = fn

    # ---------------- 登记 ----------------
    def register(self, plugin_id: str, task_id: str, interval_seconds: float,
                 fn: Callable[[], None], *, run_immediately: bool = False) -> None:
        interval = max(float(interval_seconds), 0.2)
        now = time.monotonic()
        with self._lock:
            self._tasks[(plugin_id, task_id)] = _Task(
                plugin_id, task_id, interval, fn,
                now if run_immediately else now + interval)

    def unregister_plugin(self, plugin_id: str) -> None:
        with self._lock:
            for key in [k for k in self._tasks if k[0] == plugin_id]:
                self._tasks.pop(key, None)

    def request_run(self, plugin_id: str, task_id: Optional[str] = None) -> int:
        """把已登记任务的下次运行提前到现在（唤醒语义），返回命中数。"""
        now = time.monotonic()
        hit = 0
        with self._lock:
            for (pid, tid), task in self._tasks.items():
                if pid == plugin_id and (task_id is None or tid == task_id):
                    task.next_run = min(task.next_run, now)
                    hit += 1
        return hit

    def registered(self) -> list:
        with self._lock:
            return sorted(self._tasks.keys())

    # ---------------- 运行 ----------------
    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, name="plugin-scheduler", daemon=True)
            self._thread.start()
            return True

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:  # noqa: BLE001 — 调度器自身不许死
                logger.warning("插件调度器 tick 异常", exc_info=True)
            self._stop.wait(0.5)

    def _tick(self) -> None:
        now = time.monotonic()
        due = []
        with self._lock:
            for task in self._tasks.values():
                if task.running or task.next_run > now:
                    continue
                task.running = True
                task.next_run = now + task.interval
                due.append(task)
        for task in due:
            threading.Thread(
                target=self._run_one, args=(task,),
                name=f"plugin-task-{task.plugin_id}-{task.task_id}",
                daemon=True).start()

    def _run_one(self, task: _Task) -> None:
        try:
            if self._enabled_checker is not None:
                try:
                    if not self._enabled_checker(task.plugin_id):
                        return
                except Exception:  # noqa: BLE001 — 判定失败按放行处理
                    pass
            task.fn()
        except Exception as exc:  # noqa: BLE001 — 插件任务失败只记自己账
            logger.warning(
                "插件任务失败 plugin=%s task=%s: %s",
                task.plugin_id, task.task_id, exc)
            if self._error_hook is not None:
                try:
                    self._error_hook(task.plugin_id, task.task_id, exc)
                except Exception:  # noqa: BLE001
                    pass
        finally:
            with self._lock:
                task.running = False


#: 进程内单例
scheduler = PluginScheduler()
