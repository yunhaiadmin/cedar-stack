"""试点插件：TG 榜单推送（aetrix.tg-rankpush）。

迁移自 tg_bot.scheduler 的 rankpush 调度线程：原实现每 60 秒在一个
线程里同 session 先跑 rankpush 再跑 playrank（playrank 独立 try +
失败 rollback）。迁移后由宿主调度器托管同一节拍、同一隔离口径；
两个功能各自的功能开关（bot_rankpush_enabled 等）保持不变，插件
启停是其上再加的总闸。
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

PLUGIN_ID = "aetrix.tg-rankpush"
_TICK_INTERVAL = 60.0


def _tick():
    from backend.database import SessionLocal
    from backend.tg_bot import playrank, rankpush

    db = SessionLocal()
    try:
        try:
            actions = rankpush.run_scheduled_tick(db)
            if actions:
                logger.info("rankpush 调度动作：%s", actions)
        except Exception:  # noqa: BLE001 — 与旧调度器同口径：只记日志
            logger.warning("rankpush 插件 tick 异常", exc_info=True)
        try:
            play_actions = playrank.run_scheduled_tick(db)
            if play_actions:
                logger.info("playrank 调度动作：%s", play_actions)
        except Exception:  # noqa: BLE001
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
            logger.warning("playrank 插件 tick 异常", exc_info=True)
    finally:
        db.close()


def _status(request):
    from backend.database import SessionLocal
    from backend.tg_bot import rankpush

    db = SessionLocal()
    try:
        return 200, {"rankpush_enabled": bool(rankpush.rankpush_enabled(db))}
    finally:
        db.close()


def register(ctx):
    ctx.every("tick", _TICK_INTERVAL, _tick)
    ctx.route("GET", "status", _status, scope="admin")
