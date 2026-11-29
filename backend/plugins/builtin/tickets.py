"""内置插件：工单（aetrix.tickets）。

插件化批 1（design-4 第三节）：工单整套从 core 的 user.py / admin.py
搬进本插件——用户端提单/列表/详情/消息/回复/关单 6 个端点、管理端
列表/消息/更新/回复/关单 5 个端点，行为逐项与迁移前一致（校验、
文案、通知、审计、F-P1-26 单事务、F-P1-27 条件 UPDATE 原子 reopen
全部原样保留）。

不迁表：tickets / ticket_messages 原地不动（站外工单巡检 cron 直读
tickets 表）；通知经 ctx.core.notify（staff 走 notify_staff_users、
用户事件走 notify_admin_event_quiet），用户名经 ctx.core.users.brief
的口径在核心侧批量取（列表实现里同批查询），审计经 ctx.core.audit
写回原动作名（update_ticket / reply_ticket / close_ticket）。
创建/回复提交后发 ticket.created / ticket.replied 插件事件。

模块顶层只 import 标准库，业务导入全部在函数内懒做（试点同口径，
防 import 环）。
"""
from __future__ import annotations

import logging
from datetime import datetime

logger = logging.getLogger(__name__)

PLUGIN_ID = "aetrix.tickets"

_CTX = None  # register(ctx) 时注入；handler 经 _core() 取门面


def _core():
    return _CTX.core


class TicketError(Exception):
    """业务错误 → (status, {"detail": ...})，与原 HTTPException 同口径。"""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def _session():
    from backend.database import SessionLocal

    return SessionLocal()


def _ticket_id(request) -> int:
    raw = (request.get("params") or {}).get("ticket_id", "")
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise TicketError(404, "工单不存在")


def _publish(event_type: str, payload: dict) -> None:
    from backend.plugins import events

    events.publish(event_type, payload)


# ==================== 业务实现（与原端点逐项同口径） ====================

def svc_user_list(db, user_id: int, status_filter=None) -> list:
    """≈ 原 GET /api/user/tickets：只查本人，可按状态筛，更新时间倒序。"""
    from backend import models

    query = db.query(models.Ticket).filter(
        models.Ticket.user_id == user_id
    )
    if status_filter:
        query = query.filter(models.Ticket.status == status_filter)
    tickets = query.order_by(models.Ticket.updated_at.desc()).all()
    return [
        {
            "id": t.id,
            "title": t.title,
            "category": t.category,
            "status": t.status,
            "priority": t.priority,
            "created_at": t.created_at.isoformat(),
            "updated_at": t.updated_at.isoformat(),
        }
        for t in tickets
    ]


def svc_create_ticket(db, user_id: int, title: str, category: str,
                      message: str) -> int:
    """≈ 原 POST /api/user/tickets 的落库段。"""

    def _create() -> int:
        from backend import models

        # F-P1-26 修复（随迁移保留）：工单与首条消息同一事务提交。
        # 原先两次提交，第二次提交前异常会留下无首条消息的空工单。
        ticket = models.Ticket(
            user_id=user_id,
            title=title,
            category=category,
            status="open",
            priority="medium"
        )
        db.add(ticket)
        db.flush()  # 拿到 id 但不提交，消息与工单同事务
        ticket_id = ticket.id

        # 创建工单消息
        msg = models.TicketMessage(
            ticket_id=ticket_id,
            user_id=user_id,
            message=message,
            is_admin=False
        )
        db.add(msg)
        db.commit()
        return ticket_id

    return _create()


def svc_user_detail(db, user_id: int, ticket_id: int) -> dict:
    from backend import models

    ticket = db.query(models.Ticket).filter(
        models.Ticket.id == ticket_id,
        models.Ticket.user_id == user_id
    ).first()
    if not ticket:
        raise TicketError(404, "工单不存在")
    return {
        "id": ticket.id,
        "title": ticket.title,
        "category": ticket.category,
        "status": ticket.status,
        "priority": ticket.priority,
        "created_at": ticket.created_at.isoformat(),
        "updated_at": ticket.updated_at.isoformat(),
    }


def svc_user_messages(db, user_id: int, ticket_id: int) -> list:
    from sqlalchemy.orm import joinedload

    from backend import models

    ticket = db.query(models.Ticket).filter(
        models.Ticket.id == ticket_id,
        models.Ticket.user_id == user_id
    ).first()
    if not ticket:
        raise TicketError(404, "工单不存在")

    # R32-F3（随迁移保留）：admin_name 一次 join 预加载，不逐条懒查。
    messages = db.query(models.TicketMessage).options(
        joinedload(models.TicketMessage.admin)
    ).filter(
        models.TicketMessage.ticket_id == ticket_id
    ).order_by(models.TicketMessage.created_at.asc()).all()

    result = []
    for msg in messages:
        admin_name = None
        if msg.is_admin and msg.admin:
            admin_name = msg.admin.username
        result.append({
            "id": msg.id,
            "message": msg.message,
            "is_admin": msg.is_admin,
            "created_at": msg.created_at.isoformat(),
            "admin_name": admin_name,
        })
    return result


def svc_user_reply(db, user_id: int, ticket_id: int, content: str) -> dict:
    """≈ 原 POST /api/user/tickets/{id}/messages 的落库段。"""
    from backend import models

    ticket = db.query(models.Ticket).filter(
        models.Ticket.id == ticket_id,
        models.Ticket.user_id == user_id
    ).first()

    if not ticket:
        raise TicketError(404, "工单不存在")

    if not content:
        raise TicketError(400, "回复内容不能为空")
    if len(content) > 2000:
        raise TicketError(400, "回复内容过长（最多 2000 字）")

    # F-P1-27 修复（随迁移保留）：条件 UPDATE 原子 reopen。原先
    # "检查 closed→写入 open" 非原子，管理员在检查后关闭工单，
    # 用户回复仍会把工单翻回 open。WHERE status != 'closed' 抢不到
    # 行即 400；消息与状态同事务，失败一起回滚。
    message = models.TicketMessage(
        ticket_id=ticket.id,
        user_id=user_id,
        message=content,
        is_admin=False
    )
    db.add(message)
    reopened = (
        db.query(models.Ticket)
        .filter(
            models.Ticket.id == ticket_id,
            models.Ticket.user_id == user_id,
            models.Ticket.status != "closed",
        )
        .update(
            {"status": "open", "updated_at": datetime.now()},
            synchronize_session=False,
        )
    )
    if not reopened:
        db.rollback()
        raise TicketError(400, "工单已关闭，无法回复")

    db.commit()
    return {"ticket_id": ticket.id, "title": ticket.title}


def svc_user_close(db, user_id: int, ticket_id: int) -> None:
    from backend import models

    ticket = db.query(models.Ticket).filter(
        models.Ticket.id == ticket_id,
        models.Ticket.user_id == user_id
    ).first()
    if not ticket:
        raise TicketError(404, "工单不存在")

    ticket.status = "closed"
    ticket.updated_at = datetime.now()
    db.commit()


def svc_admin_list(db, status_filter=None, category_filter=None,
                   keyword: str = "", limit: int = 50,
                   offset: int = 0) -> dict:
    """≈ 原 GET /api/admin/tickets：状态/分类筛选 + keyword（标题 /
    发起人用户名）+ 真分页信封 {total, tickets}。最新消息只取每单
    一条：子查询 max(id) 后 join 回消息表（与原实现同口径）。"""
    from sqlalchemy import func, or_

    from backend import models
    from backend.api.admin_core import _log_out
    from backend.api.pagination import pagination_params

    query = db.query(models.Ticket)
    if status_filter:
        query = query.filter(models.Ticket.status == status_filter)
    if category_filter:
        query = query.filter(models.Ticket.category == category_filter)
    if keyword and keyword.strip():
        like = f"%{keyword.strip()}%"
        matched_users = (
            db.query(models.WebUser.id)
            .filter(models.WebUser.username.ilike(like))
        )
        query = query.filter(or_(
            models.Ticket.title.ilike(like),
            models.Ticket.user_id.in_(matched_users),
        ))

    limit, offset = pagination_params(limit, offset)
    total = query.count()
    tickets = (
        query.order_by(models.Ticket.created_at.desc(), models.Ticket.id.desc())
        .offset(offset).limit(limit).all()
    )

    # F-P1-1（随迁移保留）：批量取用户与各工单最新消息（原 2N+1 次查询）。
    ticket_ids = [t.id for t in tickets]
    user_ids = {t.user_id for t in tickets}
    users = {
        u.id: u.username
        for u in db.query(models.WebUser.id, models.WebUser.username)
        .filter(models.WebUser.id.in_(list(user_ids) or [-1])).all()
    } if user_ids else {}
    latest_map: dict = {}
    if ticket_ids:
        latest_ids = (
            db.query(func.max(models.TicketMessage.id))
            .filter(models.TicketMessage.ticket_id.in_(ticket_ids))
            .group_by(models.TicketMessage.ticket_id)
        )
        latest_map = {
            m.ticket_id: m
            for m in db.query(models.TicketMessage)
            .filter(models.TicketMessage.id.in_(latest_ids)).all()
        }

    result = []
    for ticket in tickets:
        latest_message = latest_map.get(ticket.id)

        result.append({
            "id": ticket.id,
            "title": ticket.title,
            "category": ticket.category,
            "status": ticket.status,
            "priority": ticket.priority,
            "user_name": users.get(ticket.user_id, "未知"),
            "created_at": _log_out(ticket),
            "updated_at": ticket.updated_at.isoformat() if ticket.updated_at else "",
            "latest_message": latest_message.message[:100] if latest_message else "",
        })
    return {"total": total, "tickets": result}


def svc_admin_messages(db, ticket_id: int) -> list:
    from backend import models

    ticket = db.query(models.Ticket).filter(models.Ticket.id == ticket_id).first()
    if not ticket:
        raise TicketError(404, "工单不存在")

    messages = (
        db.query(models.TicketMessage)
        .filter(models.TicketMessage.ticket_id == ticket_id)
        .order_by(models.TicketMessage.created_at.asc())
        .all()
    )

    author_ids = [m.user_id for m in messages if m.user_id]
    authors = {
        u.id: u.username
        for u in db.query(models.WebUser).filter(models.WebUser.id.in_(author_ids)).all()
    } if author_ids else {}

    return [
        {
            "id": m.id,
            "message": m.message,
            "is_admin": bool(m.is_admin),
            "created_at": m.created_at.isoformat() if m.created_at else None,
            "admin_name": authors.get(m.user_id, "管理员") if m.is_admin else None,
        }
        for m in messages
    ]


def svc_admin_update(db, ticket_id: int, update_data: dict) -> dict:
    from backend import models

    ticket = db.query(models.Ticket).filter(models.Ticket.id == ticket_id).first()
    if not ticket:
        raise TicketError(404, "工单不存在")

    for key, value in update_data.items():
        setattr(ticket, key, value)
    ticket.updated_at = datetime.now()
    db.commit()
    return {"user_id": ticket.user_id, "title": ticket.title,
            "status": ticket.status}


def svc_admin_reply(db, admin_id: int, ticket_id: int, message: str,
                    close_ticket: bool) -> dict:
    from backend import models

    ticket = db.query(models.Ticket).filter(models.Ticket.id == ticket_id).first()
    if not ticket:
        raise TicketError(404, "工单不存在")

    msg = models.TicketMessage(
        ticket_id=ticket.id,
        user_id=admin_id,      # 统一账号体系：staff 回复记 WebUser.id
        message=message,
        is_admin=True,
    )
    db.add(msg)

    ticket.status = "closed" if close_ticket else "open"
    ticket.updated_at = datetime.now()
    db.commit()
    return {"user_id": ticket.user_id}


def svc_admin_close(db, ticket_id: int) -> dict:
    from backend import models

    ticket = db.query(models.Ticket).filter(models.Ticket.id == ticket_id).first()
    if not ticket:
        raise TicketError(404, "工单不存在")

    was_closed = ticket.status == "closed"
    ticket.status = "closed"
    ticket.updated_at = datetime.now()
    db.commit()
    return {"user_id": ticket.user_id, "title": ticket.title,
            "already_closed": was_closed}


def pending_counts(db) -> dict:
    """未结工单数（管理端禁用确认框展示，registry.pending_counts 调用）。"""
    from backend import models

    open_count = (
        db.query(models.Ticket)
        .filter(models.Ticket.status != "closed")
        .count()
    )
    return {"open_tickets": int(open_count)}


# ==================== 用户侧 handler ====================

def _h_user_list(request):
    db = _session()
    try:
        rows = svc_user_list(
            db, request["user"]["user_id"],
            status_filter=(request.get("query") or {}).get("status_filter"))
        return 200, rows
    except TicketError as exc:
        return exc.status, {"detail": exc.detail}
    finally:
        db.close()


def _h_user_create(request):
    body = request.get("body") or {}
    title = body.get("title")
    message = body.get("message")
    if title is None or message is None:
        return 422, {"detail": "title 与 message 为必填"}
    category = body.get("category") or "other"
    user_id = request["user"]["user_id"]
    username = request["user"].get("username", "")
    db = _session()
    try:
        ticket_id = svc_create_ticket(db, user_id, title, category, message)
    finally:
        db.close()

    _publish("ticket.created", {"ticket_id": ticket_id, "user_id": user_id})

    # 通知管理员有新工单（站内消息 + 实时推送），失败只记日志（原口径）
    db = _session()
    try:
        _core().notify.staff(
            db,
            title="🎫 新工单待处理",
            content=f"{username} 提交了工单《{title}》\n{message[:120]}",
            message_type="ticket",
            related_id=ticket_id,
        )
    except Exception as exc:  # 通知失败不应影响工单创建
        logger.warning("工单管理员通知失败: %s", exc)
    finally:
        db.close()

    return 200, {"success": True, "ticket_id": ticket_id,
                 "message": "工单创建成功"}


def _h_user_detail(request):
    db = _session()
    try:
        return 200, svc_user_detail(db, request["user"]["user_id"],
                                    _ticket_id(request))
    except TicketError as exc:
        return exc.status, {"detail": exc.detail}
    finally:
        db.close()


def _h_user_messages(request):
    db = _session()
    try:
        return 200, svc_user_messages(db, request["user"]["user_id"],
                                      _ticket_id(request))
    except TicketError as exc:
        return exc.status, {"detail": exc.detail}
    finally:
        db.close()


def _h_user_reply(request):
    body = request.get("body") or {}
    if body.get("message") is None:
        return 422, {"detail": "message 为必填"}
    content = (body.get("message") or "").strip()
    user_id = request["user"]["user_id"]
    username = request["user"].get("username", "")
    db = _session()
    try:
        info = svc_user_reply(db, user_id, _ticket_id(request), content)
    except TicketError as exc:
        return exc.status, {"detail": exc.detail}
    finally:
        db.close()

    _publish("ticket.replied", {"ticket_id": info["ticket_id"],
                                 "user_id": user_id, "actor": "user"})

    # 通知管理员（与新建工单同一链路）；通知成功后刷新一次时间戳（原口径）
    db = _session()
    try:
        _core().notify.staff(
            db,
            title="💬 工单有新回复",
            content=f"{username} 在「{info['title']}」中回复：{content[:60]}",
            message_type="ticket",
            related_id=info["ticket_id"],
        )
        from backend import models

        row = db.query(models.Ticket).filter(
            models.Ticket.id == info["ticket_id"]).first()
        if row is not None:
            row.updated_at = datetime.now()
            db.commit()
    except Exception as exc:  # 通知失败不应影响回复本身
        logger.warning("工单回复通知发送失败: %s", exc)
    finally:
        db.close()

    return 200, {"success": True, "message": "回复成功"}


def _h_user_close(request):
    db = _session()
    try:
        svc_user_close(db, request["user"]["user_id"], _ticket_id(request))
        return 200, {"success": True, "message": "工单已关闭"}
    except TicketError as exc:
        return exc.status, {"detail": exc.detail}
    finally:
        db.close()


# ==================== 管理侧 handler ====================

def _int_query(request, key: str, default: int) -> int:
    raw = (request.get("query") or {}).get(key)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise TicketError(422, f"{key} 须为整数")


def _h_admin_list(request):
    db = _session()
    try:
        query = request.get("query") or {}
        return 200, svc_admin_list(
            db,
            status_filter=query.get("status_filter"),
            category_filter=query.get("category_filter"),
            keyword=query.get("keyword", ""),
            limit=_int_query(request, "limit", 50),
            offset=_int_query(request, "offset", 0),
        )
    except TicketError as exc:
        return exc.status, {"detail": exc.detail}
    finally:
        db.close()


def _h_admin_messages(request):
    db = _session()
    try:
        return 200, svc_admin_messages(db, _ticket_id(request))
    except TicketError as exc:
        return exc.status, {"detail": exc.detail}
    finally:
        db.close()


def _h_admin_update(request):
    body = request.get("body") or {}
    # 原 TicketUpdateRequest 只有 status / priority 两字段，其余键忽略；
    # 只取请求里实际出现的键（原 exclude_unset 口径）。
    update_data = {k: body[k] for k in ("status", "priority") if k in body}
    admin_id = request["user"]["user_id"]
    db = _session()
    try:
        ticket_id = _ticket_id(request)
        info = svc_admin_update(db, ticket_id, update_data)
        _core().audit.write(db, admin_id, "update_ticket", "ticket",
                            ticket_id, update_data)
        db.commit()
    except TicketError as exc:
        return exc.status, {"detail": exc.detail}
    finally:
        db.close()

    # r46（随迁移保留）：状态已落库，通知走 quiet 守卫，失败只记日志。
    _core().notify.user_event(
        "ticket.replied",
        user_id=info["user_id"],
        title="工单状态已更新",
        content=f"您的工单「{info['title']}」状态已变更为：{info['status']}",
        related_id=ticket_id,
        from_admin_id=admin_id,
        log_ctx=f"update_ticket ticket_id={ticket_id}",
    )
    return 200, {"success": True, "message": "工单更新成功"}


def _h_admin_reply(request):
    body = request.get("body") or {}
    if body.get("message") is None:
        return 422, {"detail": "message 为必填"}
    message = body["message"]
    close_ticket = bool(body.get("close_ticket", False))
    admin_id = request["user"]["user_id"]
    db = _session()
    try:
        ticket_id = _ticket_id(request)
        info = svc_admin_reply(db, admin_id, ticket_id, message, close_ticket)
        _core().audit.write(db, admin_id, "reply_ticket", "ticket",
                            ticket_id, {"closed": close_ticket})
        db.commit()
    except TicketError as exc:
        return exc.status, {"detail": exc.detail}
    finally:
        db.close()

    _publish("ticket.replied", {"ticket_id": ticket_id,
                                 "user_id": info["user_id"],
                                 "actor": "admin"})

    # r46（随迁移保留）：回复已落库，通知走 quiet 守卫，避免管理员
    # 重试导致用户收到重复回复。
    _core().notify.user_event(
        "ticket.closed" if close_ticket else "ticket.replied",
        user_id=info["user_id"],
        title="工单已关闭" if close_ticket else "工单有新回复",
        content=message,
        related_id=ticket_id,
        from_admin_id=admin_id,
        log_ctx=f"reply_ticket ticket_id={ticket_id}",
    )
    return 200, {"success": True, "message": "回复成功"}


def _h_admin_close(request):
    admin_id = request["user"]["user_id"]
    db = _session()
    try:
        ticket_id = _ticket_id(request)
        info = svc_admin_close(db, ticket_id)
        # 关单审计（v2.30.0 补的口径随迁移保留）：谁关的、是否重复关。
        _core().audit.write(db, admin_id, "close_ticket", "ticket",
                            ticket_id,
                            {"already_closed": info["already_closed"]})
        db.commit()
    except TicketError as exc:
        return exc.status, {"detail": exc.detail}
    finally:
        db.close()

    # r46（随迁移保留）：关单已落库，通知走 quiet 守卫。
    _core().notify.user_event(
        "ticket.closed",
        user_id=info["user_id"],
        title="工单已关闭",
        content=f"您的工单「{info['title']}」已被管理员关闭",
        related_id=ticket_id,
        from_admin_id=admin_id,
        log_ctx=f"close_ticket ticket_id={ticket_id}",
    )
    return 200, {"success": True, "message": "工单已关闭"}


def register(ctx):
    global _CTX
    _CTX = ctx
    # 用户侧（/api/plugins/aetrix.tickets/tickets…）
    ctx.route("GET", "tickets", _h_user_list, scope="user")
    ctx.route("POST", "tickets", _h_user_create, scope="user")
    ctx.route("GET", "tickets/{ticket_id}", _h_user_detail, scope="user")
    ctx.route("GET", "tickets/{ticket_id}/messages", _h_user_messages,
              scope="user")
    ctx.route("POST", "tickets/{ticket_id}/messages", _h_user_reply,
              scope="user")
    ctx.route("POST", "tickets/{ticket_id}/close", _h_user_close,
              scope="user")
    # 管理侧（/api/admin/plugins/aetrix.tickets/ext/tickets…）
    ctx.route("GET", "tickets", _h_admin_list, scope="admin")
    ctx.route("GET", "tickets/{ticket_id}/messages", _h_admin_messages,
              scope="admin")
    ctx.route("PUT", "tickets/{ticket_id}", _h_admin_update, scope="admin")
    ctx.route("POST", "tickets/{ticket_id}/reply", _h_admin_reply,
              scope="admin")
    ctx.route("POST", "tickets/{ticket_id}/close", _h_admin_close,
              scope="admin")
