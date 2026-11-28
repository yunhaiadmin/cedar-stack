"""试点插件：TG 主动播报（aetrix.proactive-notify）。

迁移自核心直调：原先 media_seek / admin / missing_episodes_worker 在
求片完成时直调 tg_bot.proactive.note_store_request_completed，
transfer_variant 在转存终态直调 note_transfer_terminal，flush 靠
proactive 自管线程。迁移后核心只发事件（seek.fulfilled /
transfer.terminal），本插件订阅入队；flush 改由宿主调度器托管的
周期任务驱动（wake 语义经调度器 request_run 提前触发）。

播报判定与发送实现仍在 backend/tg_bot/proactive.py（核心 TG 宿主
能力），本插件只是契约适配层；proactive 侧另有插件启停门控，双保险。
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

PLUGIN_ID = "aetrix.proactive-notify"
_FLUSH_TASK_ID = "flush"
_FLUSH_INTERVAL = 5.0


def _on_seek_fulfilled(payload, ctx):
    from backend.database import SessionLocal
    from backend import models
    from backend.tg_bot import proactive

    request_id = payload.get("request_id")
    if not request_id:
        return
    db = ctx.session
    own = False
    if db is None:
        db = SessionLocal()
        own = True
    try:
        row = (db.query(models.MovieRequest)
               .filter(models.MovieRequest.id == int(request_id)).first())
        if row is None:
            return
        if "voter_ids" in payload:
            proactive.note_store_request_completed(
                db, row, voter_ids=payload.get("voter_ids"))
        else:
            proactive.note_store_request_completed(db, row)
        if own:
            db.commit()
    finally:
        if own:
            db.close()


def _on_transfer_terminal(payload, ctx):
    from backend.database import SessionLocal
    from backend.emby_server import models as emby_models
    from backend.tg_bot import proactive

    job_id = payload.get("job_id")
    if not job_id:
        return
    db = ctx.session
    own = False
    if db is None:
        db = SessionLocal()
        own = True
    try:
        job = (db.query(emby_models.TransferJob)
               .filter(emby_models.TransferJob.id == int(job_id)).first())
        if job is None:
            return
        proactive.note_transfer_terminal(db, job)
        if own:
            db.commit()
    finally:
        if own:
            db.close()


def _flush_tick():
    from backend.database import SessionLocal
    from backend.tg_bot import proactive

    db = SessionLocal()
    try:
        proactive.flush_due(db)
    finally:
        db.close()


def _status(request):
    from backend.database import SessionLocal
    from backend.tg_bot import proactive

    db = SessionLocal()
    try:
        return 200, {
            "store_arrival_enabled": bool(proactive.store_arrival_enabled(db)),
            "transfer_done_enabled": bool(proactive.transfer_done_enabled(db)),
            "flusher_env_enabled": bool(proactive._flusher_enabled()),
        }
    finally:
        db.close()


def _flush_now(request):
    from backend.database import SessionLocal
    from backend.tg_bot import proactive

    db = SessionLocal()
    try:
        sent = proactive.flush_due(db)
        return 200, {"sent": int(sent or 0)}
    finally:
        db.close()


def register(ctx):
    ctx.on("seek.fulfilled", _on_seek_fulfilled)
    ctx.on("transfer.terminal", _on_transfer_terminal)
    ctx.every(_FLUSH_TASK_ID, _FLUSH_INTERVAL, _flush_tick)
    ctx.route("GET", "status", _status, scope="admin")
    ctx.route("POST", "flush-now", _flush_now, scope="admin")
