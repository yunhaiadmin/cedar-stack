"""试点插件：TG 更新简报（aetrix.tg-updatedigest）。

迁移自 tg_bot.scheduler 的简报调度线程：原实现每 60 秒跑一次
updatedigest.run_scheduled_tick。迁移后由宿主调度器托管同一节拍；
功能开关 bot_update_digest_enabled 保持不变，插件启停是总闸。
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

PLUGIN_ID = "aetrix.tg-updatedigest"
_TICK_INTERVAL = 60.0


def _tick():
    from backend.database import SessionLocal
    from backend.tg_bot import updatedigest

    db = SessionLocal()
    try:
        actions = updatedigest.run_scheduled_tick(db)
        if actions:
            logger.info("updatedigest 调度动作：%s", actions)
    except Exception:  # noqa: BLE001 — 与旧调度器同口径：只记日志
        logger.warning("updatedigest 插件 tick 异常", exc_info=True)
    finally:
        db.close()


def _status(request):
    from backend.database import SessionLocal
    from backend.tg_bot import updatedigest

    db = SessionLocal()
    try:
        return 200, {"digest_enabled": bool(updatedigest.digest_enabled(db))}
    finally:
        db.close()


def register(ctx):
    ctx.every("tick", _TICK_INTERVAL, _tick)
    ctx.route("GET", "status", _status, scope="admin")
