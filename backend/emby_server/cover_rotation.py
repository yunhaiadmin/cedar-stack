"""封面每日定时换组调度（NovaEmby 借鉴·封面线）。

刷新档位 ``cover_refresh_mode == "daily"`` 的库，每天到点后把封面
重拼排进既有的异步封面队列（``library_cover.enqueue_cover_regeneration``）：

- 只入队不渲染：渲染仍由封面 worker 按库合并、限速执行，本调度
  线程不占渲染 CPU（低优先级、有界——每轮入队数有上限）；
- 手传封面（来源 upload）在入队前就跳过，队列 worker 侧还有第二
  道闸，自动路径绝不碰手传图；
- 一天只跑一轮：上次运行日期存 system_configs，进程重启不重复跑；
- 没选样式的库跳过（没有可复用的配置，重画必然失败）。
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime

from backend.emby_server import library_covers
from backend.emby_server.env_util import env_float, env_int
from backend.models import SystemConfig

logger = logging.getLogger(__name__)

#: 检查间隔（秒）：半小时醒一次看是否到点，不做秒级轮询
CHECK_INTERVAL = env_float("COVER_ROTATION_CHECK_SECONDS", 1800.0, 60.0)
#: 每日换组的触发时刻（本地时间，时）：到点后当天首个检查周期执行
ROTATION_HOUR = env_int("COVER_DAILY_ROTATION_HOUR", 5, 0, 23)
#: 单轮最多入队的库数：队列本身按库合并 + 限速，这里再封一层顶
MAX_LIBS_PER_RUN = env_int("COVER_DAILY_ROTATION_MAX_LIBS", 200, 1)
#: 上次运行日期在 system_configs 里的键（值为 ISO 日期字符串）
LAST_RUN_KEY = "library_cover_daily_rotation_last_date"

_SCHEDULER_STARTED = False
_SCHEDULER_LOCK = threading.Lock()


def _last_run_date(db) -> str | None:
    row = db.query(SystemConfig).filter(SystemConfig.key == LAST_RUN_KEY).first()
    if row is None:
        return None
    return (row.value or "").strip() or None


def _mark_ran(db, day: str) -> None:
    row = db.query(SystemConfig).filter(SystemConfig.key == LAST_RUN_KEY).first()
    if row is None:
        db.add(SystemConfig(key=LAST_RUN_KEY, value=day))
    else:
        row.value = day
    db.commit()


def rotation_due(db, now: datetime) -> bool:
    """是否该跑今天这一轮：到点（ROTATION_HOUR 点后）且今天还没跑过。"""
    if now.hour < ROTATION_HOUR:
        return False
    return _last_run_date(db) != now.date().isoformat()


def run_daily_rotation(db, now: datetime | None = None) -> int:
    """跑一轮每日换组，返回新建入队的库数；未到期/已跑过 → 0。

    逐库判据与扫描钩子、队列 worker 同口径：daily 档 + 已选样式 +
    非手传封面。单个库入队失败只记日志，不拖垮整轮；跑完（哪怕
    0 个库入队）都写日期标记，保证一天只跑一轮。
    """
    from backend.api.library_cover import enqueue_cover_regeneration
    from backend.emby_server import models as em

    now = now or datetime.now()
    if not rotation_due(db, now):
        return 0
    enqueued = 0
    libs = db.query(em.Library).order_by(em.Library.id).all()
    for lib in libs:
        if enqueued >= MAX_LIBS_PER_RUN:
            break
        if library_covers.cover_refresh_mode_of(lib) != library_covers.COVER_REFRESH_DAILY:
            continue
        if not getattr(lib, "cover_template", None):
            continue
        if library_covers.has_manual_cover(lib):
            continue
        try:
            if enqueue_cover_regeneration(lib.id):
                enqueued += 1
        except Exception:  # noqa: BLE001 — 单个库入队失败不拖垮整轮
            logger.warning("封面每日换组入队失败 library_id=%s", lib.id,
                           exc_info=True)
    _mark_ran(db, now.date().isoformat())
    if enqueued:
        logger.info("封面每日换组：已排队 %s 个库", enqueued)
    return enqueued


def _tick() -> None:
    from backend.database import SessionLocal

    db = SessionLocal()
    try:
        run_daily_rotation(db)
    finally:
        db.close()


def start_cover_rotation_scheduler() -> bool:
    """启动换组调度线程（同一进程只启动一次；daemon）。"""
    global _SCHEDULER_STARTED
    with _SCHEDULER_LOCK:
        if _SCHEDULER_STARTED:
            return False
        _SCHEDULER_STARTED = True

    def _loop() -> None:
        while True:
            threading.Event().wait(CHECK_INTERVAL)
            try:
                _tick()
            except Exception as exc:  # noqa: BLE001 — 调度线程绝不能退出
                logger.warning("封面换组调度检查异常：%s", exc)

    threading.Thread(target=_loop, daemon=True,
                     name="cover-rotation-scheduler").start()
    logger.info("封面每日换组调度已启动（每 %s 秒检查一次）", CHECK_INTERVAL)
    return True
