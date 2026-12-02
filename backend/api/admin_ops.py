"""
管理后台运营 API（卡码体系 / 设备风控 / 登录与安全日志）

借鉴 twilight-kotomi 的运营面板核心运营能力，与 `backend/api/admin.py`
（用户、套餐、经济、审计等既有管理面）分文件维护，避免单文件继续膨胀。

- 卡码：类型化生成（续期码 / 白名单码 / 诱饵码 / 指名码；注册码已下线，只剩存量行）、总览统计、停用与回收
- 设备：跨用户设备审查、封禁（同时吊销该设备令牌）、移除（踢下线）
- 日志：登录成功/失败、设备超限、诱饵码触发等风控事件筛选与清理

鉴权与管理端完全一致：复用 `get_current_admin`（is_staff 的 WebUser）+ JWT。
"""
import logging
from datetime import datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend import (authlog, codes, devices, library_scope, models,
                     realms, share_guard)
from backend import go_biz, access_guard  # noqa: E402  - 与其余模块同一行导入
from backend.api.invitation import _generate_invite_code
from backend.api.admin_core import _audit, get_current_admin
from backend.api.pagination import pagination_params
from backend.usernames import find_users_by_username_ci
from backend.database import get_db

logger = logging.getLogger(__name__)

admin_ops_router = APIRouter(prefix="/api/admin", tags=["管理后台·运营"])


# ==================== 卡码体系 ====================


def _code_state(code: models.RegistrationCode, now: datetime) -> str:
    if not code.is_active:
        return "disabled"
    if code.expires_at and code.expires_at < now:
        return "expired"
    if code.max_uses and (code.use_count or 0) >= code.max_uses:
        return "used_up"
    return "active"


def _code_state_sql(now: datetime):
    """F-P1-7：_code_state 的 SQL 等价表达式（CASE），供状态过滤/统计下推用。

    口径与 Python 版严格一致：
    disabled = is_active 假；expired = expires_at 非空且已过；
    used_up = max_uses>0 且 use_count>=max_uses；其余 active。
    NULL 与 False 都判停用（isnot(True)），与 Python `not is_active` 口径一致（F-P1-7 NULL 对齐修复）。
    """
    return case(
        (models.RegistrationCode.is_active.isnot(True), "disabled"),
        (
            and_(
                models.RegistrationCode.expires_at.isnot(None),
                models.RegistrationCode.expires_at < now,
            ),
            "expired",
        ),
        (
            and_(
                models.RegistrationCode.max_uses.isnot(None),
                models.RegistrationCode.max_uses > 0,
                func.coalesce(models.RegistrationCode.use_count, 0)
                >= models.RegistrationCode.max_uses,
            ),
            "used_up",
        ),
        else_="active",
    )


def _code_usernames(db: Session, code: models.RegistrationCode) -> list:
    ids = [int(i) for i in str(code.used_by or "").split(",") if str(i).strip().isdigit()]
    if not ids:
        return []
    rows = db.query(models.WebUser.id, models.WebUser.username).filter(
        models.WebUser.id.in_(ids)
    ).all()
    return [{"id": r[0], "username": r[1]} for r in rows]


def _resolve_user_name(db: Session, user_id) -> str:
    if not user_id:
        return ""
    row = db.query(models.WebUser.username).filter(
        models.WebUser.id == user_id).first()
    return row[0] if row else ""


def _resolve_agent_name(db: Session, agent_id) -> str:
    """代理展示名 = 代理账号的站内用户名（查不到回退「代理 #id」）。"""
    if not agent_id:
        return ""
    agent = db.query(models.Agent).filter(models.Agent.id == agent_id).first()
    if agent is None:
        return f"代理 #{agent_id}"
    return _resolve_user_name(db, agent.user_id) or f"代理 #{agent_id}"


def code_dto(db: Session, code: models.RegistrationCode, now: Optional[datetime] = None,
             realm_names: Optional[dict] = None,
             used_by_map: Optional[dict] = None,
             creator_names: Optional[dict] = None,
             agent_names: Optional[dict] = None) -> dict:
    """used_by_map：F-P1-7 批量预取的 {code_id: used_by 用户列表}，传了就不再逐码查库。

    creator_names / agent_names：出品人批量预取（{user_id: 用户名} /
    {agent_id: 展示名}），列表接口传；单码调用不传时逐码现查。
    """
    now = now or datetime.now()
    code_type = int(code.code_type or codes.CODE_TYPE_REGISTER)
    days = code.days if code.days is not None else codes.DEFAULT_DAYS
    if realm_names is None:
        realm_names = {r.id: r.name for r in realms.list_realms(db)}
    created_by_name = (
        creator_names.get(code.created_by, "")
        if creator_names is not None
        else _resolve_user_name(db, code.created_by))
    agent_name = (
        agent_names.get(code.agent_id, "")
        if agent_names is not None
        else _resolve_agent_name(db, code.agent_id))
    return {
        "id": code.id,
        "code": code.code,
        # 卡码是一个服一个的：它开的是哪个服的会员，列表里得看得出来
        "realm_id": code.realm_id,
        "realm_name": realm_names.get(code.realm_id, "") if code.realm_id else "",
        "code_type": code_type,
        "code_type_name": codes.CODE_TYPE_NAMES.get(code_type, "卡码"),
        "days": days,
        "days_text": codes.format_days(days),
        "is_permanent": days < 0,
        "is_decoy": codes.is_honeypot(code),
        "target_username": code.target_username or "",
        "source": code.source or "admin",
        # 出品人：管理员直发看 created_by，代理出品看 agent（码列表
        # 按出品人筛选/展示用；老码两列为空时展示名为空串）
        "created_by": code.created_by,
        "created_by_name": created_by_name,
        "agent_id": code.agent_id,
        "agent_name": agent_name,
        # M1 奖励类型：列表里要分得出这张码送什么
        "reward_type": getattr(code, "reward_type", "subscription") or "subscription",
        "balance_value": (f"{code.balance_value:.2f}"
                          if getattr(code, "balance_value", None) is not None
                          else None),
        "max_uses": code.max_uses,
        "use_count": code.use_count or 0,
        "is_active": bool(code.is_active),
        "state": _code_state(code, now),
        "note": code.note,
        "expires_at": code.expires_at.isoformat() if code.expires_at else None,
        "used_by": used_by_map.get(code.id) if used_by_map is not None else _code_usernames(db, code),
        "created_at": code.created_at.isoformat() if code.created_at else None,
        # 批次维度（2026-11-29 参数补全）：管理侧要看得见批——按批筛选、
        # 批次列表、按批停用/导出都靠 batch_id；batch_name / starts_at /
        # per_user_limit 是本批的生成参数，随 DTO 一并下发（存量行全 NULL）。
        "batch_id": getattr(code, "batch_id", None),
        "batch_name": getattr(code, "batch_name", None),
        "starts_at": (code.starts_at.isoformat()
                      if getattr(code, "starts_at", None) else None),
        "per_user_limit": getattr(code, "per_user_limit", None),
    }


@admin_ops_router.get("/registration-codes/list")
def list_codes(
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    code_type: Optional[int] = None,
    exclude_code_type: Optional[int] = None,
    state: str = "",
    keyword: str = "",
    source: str = "",
    created_by: Optional[int] = None,
    agent_id: Optional[int] = None,
    batch_id: str = "",
    realm_id: Optional[int] = None,
    limit: int = 100,
    offset: int = 0,
    request: Request = None,
):
    """卡码列表（类型 / 状态 / 关键字 / 出品人 / 归属服筛选 + 分页）

    卡码是一个服一个的：``realm_id=0`` 看全部服，不传看当前服。
    注册码已下线（2026-11-15），原注册码分区随之取消；会员卡码页
    传 ``exclude_code_type=1`` 把存量注册码排除在外，统计页仍可按
    ``code_type=1`` 查存量行做审计。
    """
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    scope_id = None if realm_id == 0 else (realm_id or realms.active_realm_id(db))
    query = realms.scope(db.query(models.RegistrationCode),
                         models.RegistrationCode.realm_id, scope_id)
    if code_type:
        query = query.filter(models.RegistrationCode.code_type == code_type)
    if exclude_code_type:
        query = query.filter(models.RegistrationCode.code_type != exclude_code_type)
    if source:
        query = query.filter(models.RegistrationCode.source == source)
    if created_by:
        query = query.filter(models.RegistrationCode.created_by == created_by)
    if agent_id:
        query = query.filter(models.RegistrationCode.agent_id == agent_id)
    if batch_id:
        # 按批筛选（2026-11-29 参数补全）：batch_id 已有索引，精确匹配
        query = query.filter(models.RegistrationCode.batch_id == batch_id)
    kw = (keyword or "").strip()
    if kw:
        like = f"%{kw}%"
        query = query.filter(or_(
            models.RegistrationCode.code.ilike(like),
            models.RegistrationCode.note.ilike(like),
            models.RegistrationCode.target_username.ilike(like),
        ))

    now = datetime.now()
    # F-P1-7：状态过滤下推 SQL（CASE 与 _code_state 同口径），再走 SQL 分页。
    # 原实现全量 .all() 后内存过滤+切片：limit=1 也要把全部匹配行传进内存。
    if state:
        if state not in ("active", "disabled", "expired", "used_up"):
            raise HTTPException(status_code=400, detail=f"未知状态：{state}")
        query = query.filter(_code_state_sql(now) == state)
    # 本接口历史上限 300（卡码批量管理场景），保持不变；只修"读全量"问题
    limit, offset = pagination_params(limit, offset, default_limit=100, max_limit=300)
    total = query.count()
    page = (
        query.order_by(models.RegistrationCode.created_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    realm_names = {r.id: r.name for r in realms.list_realms(db)}
    # code_dto 内逐码查 used_by 用户名也是 N+1：本页一次查完
    _used_ids: list[int] = []
    for c in page:
        _used_ids.extend(
            int(i) for i in str(c.used_by or "").split(",") if str(i).strip().isdigit()
        )
    _uname = (
        {
            r[0]: r[1]
            for r in db.query(models.WebUser.id, models.WebUser.username)
            .filter(models.WebUser.id.in_(_used_ids or [-1]))
            .all()
        }
        if _used_ids
        else {}
    )
    used_by_map = {
        c.id: [
            {"id": i, "username": _uname[i]}
            for i in (
                int(x) for x in str(c.used_by or "").split(",") if str(x).strip().isdigit()
            )
            if i in _uname
        ]
        for c in page
    }
    # 出品人展示名同样批量预取，避免逐码查库：管理员看 created_by，
    # 代理出品经 Agent.user_id 落到代理账号的用户名
    _creator_ids = {c.created_by for c in page if c.created_by}
    creator_names = (
        {
            r[0]: r[1]
            for r in db.query(models.WebUser.id, models.WebUser.username)
            .filter(models.WebUser.id.in_(_creator_ids))
            .all()
        }
        if _creator_ids
        else {}
    )
    _agent_ids = {c.agent_id for c in page if c.agent_id}
    agent_names: dict = {}
    if _agent_ids:
        _agents = db.query(models.Agent).filter(
            models.Agent.id.in_(_agent_ids)).all()
        _agent_user_names = {
            r[0]: r[1]
            for r in db.query(models.WebUser.id, models.WebUser.username)
            .filter(models.WebUser.id.in_({a.user_id for a in _agents} or {-1}))
            .all()
        }
        agent_names = {
            a.id: _agent_user_names.get(a.user_id) or f"代理 #{a.id}"
            for a in _agents
        }
    return {
        "total": total,
        "realm_id": scope_id,
        "realm_name": realms.realm_snapshot(db, scope_id).name if scope_id else "全部服",
        "realms": [{"id": r.id, "name": r.name} for r in realms.list_realms(db)],
        "codes": [code_dto(db, c, now, realm_names, used_by_map,
                           creator_names, agent_names) for c in page],
    }


@admin_ops_router.get("/registration-codes/{code_id}/redemptions")
def list_code_redemptions(
    code_id: int,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """单张码的核销流水：谁在何时核销了它（核销记录表为唯一出处）。

    会员卡码页看核销明细走这里；存量注册码的历史核销同样落在这张
    表（code_kind='reg'），口径一致。
    """
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    code = db.query(models.RegistrationCode).filter(
        models.RegistrationCode.id == code_id
    ).first()
    if not code:
        raise HTTPException(status_code=404, detail="卡码不存在")
    rows = (
        db.query(models.CodeRedemption)
        .filter(models.CodeRedemption.code_kind == codes.REDEMPTION_KIND_REG,
                models.CodeRedemption.code_id == code.id)
        .order_by(models.CodeRedemption.created_at)
        .all()
    )
    names = {
        r[0]: r[1]
        for r in db.query(models.WebUser.id, models.WebUser.username)
        .filter(models.WebUser.id.in_({r.user_id for r in rows} or {-1}))
        .all()
    }
    items = [
        {
            "user_id": r.user_id,
            "username": names.get(r.user_id, ""),
            "redeemed_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]
    return {"code_id": code.id, "code": code.code,
            "total": len(items), "items": items}


@admin_ops_router.get("/registration-codes/stats")
def code_stats(
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    realm_id: Optional[int] = None,
    request: Request = None,
):
    """卡码总览：按类型统计 + 诱饵命中 + 累计授予天数（按服；``realm_id=0`` 为全部服）"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    scope_id = None if realm_id == 0 else (realm_id or realms.active_realm_id(db))
    base = realms.scope(db.query(models.RegistrationCode),
                        models.RegistrationCode.realm_id, scope_id)
    now = datetime.now()
    # F-P1-7：统计下推 SQL（原全量 .all() 后 Python 循环）。
    # 诱饵码判定：is_honeypot 看 code.upper().startswith("HONEY-")，SQL 等价写法；
    # code_type 口径与 Python ``c.code_type or CODE_TYPE_REGISTER`` 一致（0/NULL→1）。
    state_expr = _code_state_sql(now)
    is_decoy = func.upper(models.RegistrationCode.code).like("HONEY-%")
    days_col = func.coalesce(models.RegistrationCode.days, codes.DEFAULT_DAYS)
    used_col = func.coalesce(models.RegistrationCode.use_count, 0)
    type_col = func.coalesce(
        func.nullif(models.RegistrationCode.code_type, 0), codes.CODE_TYPE_REGISTER
    )

    agg = (
        base.with_entities(
            func.count().label("total"),
            func.sum(case((state_expr == "active", 1), else_=0)).label("active"),
            func.sum(case((state_expr == "disabled", 1), else_=0)).label("disabled"),
            func.sum(case((state_expr == "expired", 1), else_=0)).label("expired"),
            func.sum(case((state_expr == "used_up", 1), else_=0)).label("used_up"),
            func.sum(case((is_decoy, 1), else_=0)).label("decoy_total"),
            func.sum(case((and_(is_decoy, used_col > 0), 1), else_=0)).label("decoy_triggered"),
            func.sum(
                case((and_(~is_decoy, days_col > 0), days_col * used_col), else_=0)
            ).label("days_granted"),
        ).first()
    )
    type_rows = (
        base.with_entities(
            type_col.label("code_type"),
            func.count().label("total"),
            func.sum(used_col).label("used"),
            func.sum(case((state_expr == "active", 1), else_=0)).label("available"),
        )
        .group_by(type_col)
        .all()
    )
    by_type = [
        {
            "code_type": int(r.code_type),
            "code_type_name": codes.CODE_TYPE_NAMES.get(int(r.code_type), "卡码"),
            "total": int(r.total or 0),
            "used": int(r.used or 0),
            "available": int(r.available or 0),
        }
        for r in type_rows
    ]

    return {
        "total": int(agg.total or 0),
        "active": int(agg.active or 0),
        "disabled": int(agg.disabled or 0),
        "expired": int(agg.expired or 0),
        "used_up": int(agg.used_up or 0),
        "decoy": {"total": int(agg.decoy_total or 0),
                  "triggered": int(agg.decoy_triggered or 0)},
        "days_granted": int(agg.days_granted or 0),
        "realm_id": scope_id,
        "realm_name": realms.realm_snapshot(db, scope_id).name if scope_id else "全部服",
        "by_type": sorted(by_type, key=lambda x: x["code_type"]),
    }


# ==================== 卡码批次维度（2026-11-29 参数补全） ====================
# 一人一批一码（2026-11-23）此前只在核销侧生效：管理侧看不见批、查不了
# 「某批还剩多少」、停用要逐张 PATCH。本组端点把批次维度补齐：列表聚合、
# 按批批量停用、按批导出。批次以 batch_id 全局定位（uuid，跨服唯一），
# 不再叠服作用域；只有列表聚合沿用 list 的服口径方便面板按服看。


@admin_ops_router.get("/registration-codes/batches")
def list_code_batches(
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    realm_id: Optional[int] = None,
    limit: int = 100,
    offset: int = 0,
    request: Request = None,
):
    """批次列表：按 batch_id 聚合（总数 / 已核销数 / 可用数 / 批次名 / 出品人）

    只含真批次（batch_id 非空）；存量无批码各自成批、不进此列表。
    ``realm_id=0`` 看全部服，不传看当前服（与 list 同口径）。
    """
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    scope_id = None if realm_id == 0 else (realm_id or realms.active_realm_id(db))
    base = realms.scope(db.query(models.RegistrationCode),
                        models.RegistrationCode.realm_id, scope_id)
    base = base.filter(models.RegistrationCode.batch_id.isnot(None))
    now = datetime.now()
    state_expr = _code_state_sql(now)
    rows = (
        base.with_entities(
            models.RegistrationCode.batch_id.label("batch_id"),
            func.max(models.RegistrationCode.batch_name).label("batch_name"),
            func.count().label("total"),
            func.sum(func.coalesce(models.RegistrationCode.use_count, 0)).label("used"),
            func.sum(case((state_expr == "active", 1), else_=0)).label("active"),
            func.max(models.RegistrationCode.code_type).label("code_type"),
            func.max(models.RegistrationCode.reward_type).label("reward_type"),
            func.max(models.RegistrationCode.realm_id).label("realm_id"),
            func.max(models.RegistrationCode.created_by).label("created_by"),
            func.min(models.RegistrationCode.created_at).label("first_created_at"),
            func.max(models.RegistrationCode.created_at).label("last_created_at"),
        )
        .group_by(models.RegistrationCode.batch_id)
        .order_by(func.max(models.RegistrationCode.created_at).desc())
        .all()
    )
    total = len(rows)
    limit, offset = pagination_params(limit, offset, default_limit=100, max_limit=300)
    page = rows[offset:offset + limit]
    realm_names = {r.id: r.name for r in realms.list_realms(db)}
    creator_names = (
        {
            r[0]: r[1]
            for r in db.query(models.WebUser.id, models.WebUser.username)
            .filter(models.WebUser.id.in_({r.created_by for r in page if r.created_by}))
            .all()
        }
        if page
        else {}
    )
    batches = [
        {
            "batch_id": r.batch_id,
            "batch_name": r.batch_name,
            "total": int(r.total or 0),
            # 已核销数 = 本批 use_count 合计（与 stats 的 used 同口径）
            "used": int(r.used or 0),
            "active": int(r.active or 0),
            "code_type": int(r.code_type or codes.CODE_TYPE_REGISTER),
            "code_type_name": codes.CODE_TYPE_NAMES.get(
                int(r.code_type or codes.CODE_TYPE_REGISTER), "卡码"),
            "reward_type": r.reward_type or "subscription",
            "realm_id": r.realm_id,
            "realm_name": realm_names.get(r.realm_id, "") if r.realm_id else "",
            "created_by": r.created_by,
            "created_by_name": creator_names.get(r.created_by, ""),
            "first_created_at": (r.first_created_at.isoformat()
                                 if r.first_created_at else None),
            "last_created_at": (r.last_created_at.isoformat()
                                if r.last_created_at else None),
        }
        for r in page
    ]
    return {"total": total, "realm_id": scope_id, "batches": batches}


@admin_ops_router.post("/registration-codes/batches/{batch_id}/disable")
def disable_code_batch(
    batch_id: str,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """按批批量停用：整批 is_active=False（只翻启停、不删行，核销痕迹保留）

    与单码 PATCH 停用同一语义；已停用的不重复计数。批次不存在返回 404。
    """
    rows = db.query(models.RegistrationCode).filter(
        models.RegistrationCode.batch_id == batch_id
    ).all()
    if not rows:
        raise HTTPException(status_code=404, detail="批次不存在")
    changed = 0
    for row in rows:
        if row.is_active:
            row.is_active = False
            changed += 1
    db.commit()

    _audit(db, current_admin, "disable_registration_code_batch",
           "registration_code_batch", None,
           {"batch_id": batch_id, "batch_name": rows[0].batch_name,
            "total": len(rows), "disabled": changed})
    db.commit()
    return {"success": True, "batch_id": batch_id,
            "total": len(rows), "disabled": changed,
            "message": f"已停用本批 {changed} 张卡码（共 {len(rows)} 张）"}


@admin_ops_router.get("/registration-codes/batches/{batch_id}/export")
def export_code_batch(
    batch_id: str,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """按批导出：纯文本、一行一码（按生成顺序），供把整批发给渠道。

    批次不存在返回 404。与其他 GET 同口径不写审计（读操作）。
    """
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    rows = (
        db.query(models.RegistrationCode)
        .filter(models.RegistrationCode.batch_id == batch_id)
        .order_by(models.RegistrationCode.id)
        .all()
    )
    if not rows:
        raise HTTPException(status_code=404, detail="批次不存在")
    body = "\n".join(r.code for r in rows) + "\n"
    return PlainTextResponse(
        body,
        headers={"Content-Disposition": f'attachment; filename="batch-{batch_id}.txt"'},
    )


class CodeGenerateRequest(BaseModel):
    """类型化卡码生成"""
    # 默认续期码；ge/le 仍放行 1 是为了让存量调用传 1 时走到端点层的
    # 明确拒绝（「注册码已停用」），而不是 pydantic 的含糊校验错误。
    code_type: int = Field(default=codes.CODE_TYPE_RENEW, ge=1, le=3)
    count: int = Field(default=1, ge=1, le=200)
    days: Optional[int] = Field(default=None, ge=-1, le=36500)
    max_uses: int = Field(default=1, ge=1, le=1000)
    expires_days: int = Field(default=30, ge=1, le=3650)
    algorithm: str = codes.DEFAULT_ALGORITHM
    is_decoy: bool = False
    target_username: str = ""
    note: str = ""
    # 这张卡码开通哪个服的会员（留空 = 当前服）
    realm_id: Optional[int] = None
    # M1：奖励类型
    reward_type: str = Field(default="subscription")
    points_value: int = Field(default=0, ge=0)
    # 余额型（reward_type=balance）：入账面额（元），字符串收避免 float 丢精度
    balance_value: str = Field(default="0", max_length=32)
    discount_pct: int = Field(default=0, ge=0, le=100)
    # ===== 参数补全（2026-11-29）=====
    # 生效起始时间：不填 = 生成即可用；填了则未到点核销拒绝（活动码提前发）
    starts_at: Optional[datetime] = None
    # 批次命名：整批共用的人类可读名，随批写入每张码
    batch_name: str = Field(default="", max_length=100)
    # 用户级限领微调：0/不填 = 未设置（走一人一批一码硬规则）；
    # 填了也只作显式声明与纵深校验，不放宽硬规则（见 codes.batch_per_user_limit）
    per_user_limit: Optional[int] = Field(default=None, ge=0, le=1000)


@admin_ops_router.post("/registration-codes/generate")
def generate_codes(
    request: CodeGenerateRequest,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """批量生成类型化卡码"""
    if request.algorithm not in codes.RANDOM_ALGORITHMS:
        raise HTTPException(status_code=400, detail="随机算法不支持")
    if (request.reward_type or "").strip().lower() == "points":
        # 能量已随货币下线（2026-11-13）：能量卡码不可核销，不许再生成。
        raise HTTPException(status_code=400, detail="能量卡码已下线，不能再生成")
    if request.code_type == codes.CODE_TYPE_REGISTER:
        # 注册码已整体下线（2026-11-15）：不再生成，存量行只留审计。
        raise HTTPException(status_code=400, detail="注册码已停用，不能再生成")

    days = request.days if request.days is not None else codes.DEFAULT_DAYS
    if request.code_type == codes.CODE_TYPE_WHITELIST:
        days = -1  # 白名单码语义即长期有效（与 codes.grant_days_for 口径一致）

    target_username = (request.target_username or "").strip()
    if target_username:
        # 指名 target 按大小写不敏感查：命中多个异壳账号时这张码给谁都说不清，
        # 生成阶段就明确拒绝（旧行为 .first() 任选一个等于默认指给了某个人）。
        target_matches = find_users_by_username_ci(db, target_username)
        if not target_matches:
            raise HTTPException(status_code=400, detail=f"指名账号不存在：{target_username}")
        if len(target_matches) > 1:
            raise HTTPException(status_code=400, detail=f"指名账号不唯一：{target_username}")

    target_realm = realms.claim(db, request.realm_id)
    if not realms.get_realm(db, target_realm):
        raise HTTPException(status_code=400, detail=f"服不存在: #{target_realm}")

    expires_at = datetime.now() + timedelta(days=request.expires_days)
    # 生效起始时间必须早于过期时间，否则这批码永远用不了——生成阶段拦下
    if request.starts_at is not None and request.starts_at >= expires_at:
        raise HTTPException(status_code=400, detail="生效时间必须早于过期时间")
    batch_name = (request.batch_name or "").strip() or None
    per_user_limit = request.per_user_limit or None
    # 一人一批一码（2026-11-23）：本次生成整批共用一个 batch_id，
    # 核销时同一用户只许领其中一张（见 codes.claim_code）。
    batch_id = codes.new_batch_id()
    created = []
    for index in range(1, request.count + 1):
        raw = ""
        for _attempt in range(20):
            raw = codes.render_code(
                code_type=request.code_type, days=days, index=index,
                algorithm=request.algorithm, decoy=bool(request.is_decoy),
            )
            if not db.query(models.RegistrationCode).filter(
                models.RegistrationCode.code == raw
            ).first():
                break
        else:
            raise HTTPException(status_code=500, detail="卡码生成冲突，请重试")

        # M1：校验奖励类型
        if request.reward_type not in ("subscription", "points", "discount", "balance"):
            raise HTTPException(status_code=400, detail="reward_type 非法")
        # 交叉校验「奖励类型 × 面额」：坏卡一旦入库，用户核销时才会失败
        # （见 codes.redeem_code 里的 points<=0 / pct<=0 or pct>=100 判断），
        # 不如在生成阶段就拦截。
        if request.reward_type == "points" and request.points_value <= 0:
            raise HTTPException(status_code=400, detail="积分型卡码必须设置积分面额（points_value > 0）")
        if request.reward_type == "discount" and not (1 <= request.discount_pct <= 99):
            raise HTTPException(status_code=400, detail="折扣型卡码的 discount_pct 必须在 1-99 之间（85=八五折）")
        balance_amount = None
        if request.reward_type == "balance":
            # 余额码（钱包批 1）：面额必须 >0；白名单码走 code_type 的永久化
            # 分支、会吞掉奖励分派，组合直接拒绝，免得生成出「核销了不到账」的码。
            from decimal import Decimal, InvalidOperation

            from backend.agents import money as _money

            if request.code_type == codes.CODE_TYPE_WHITELIST:
                raise HTTPException(status_code=400, detail="余额型卡码不能与白名单码组合")
            try:
                balance_amount = _money(Decimal(str(request.balance_value).strip()))
            except (InvalidOperation, ValueError):
                raise HTTPException(status_code=400, detail="余额型卡码的面额格式不正确")
            if balance_amount <= 0:
                raise HTTPException(status_code=400, detail="余额型卡码必须设置面额（balance_value > 0）")
        code = models.RegistrationCode(
            code=raw,
            max_uses=request.max_uses,
            use_count=0,
            is_active=True,
            note=request.note or None,
            expires_at=expires_at,
            created_by=current_admin.id,
            code_type=request.code_type,
            days=days,
            target_username=target_username or None,
            source="admin",
            realm_id=target_realm,
            reward_type=request.reward_type,
            points_value=request.points_value,
            balance_value=balance_amount if balance_amount is not None else 0,
            discount_pct=request.discount_pct,
            batch_id=batch_id,
            starts_at=request.starts_at,
            batch_name=batch_name,
            per_user_limit=per_user_limit,
        )
        db.add(code)
        created.append(code)

    db.commit()
    for c in created:
        db.refresh(c)

    type_name = codes.CODE_TYPE_NAMES.get(request.code_type, "卡码")
    realm_name = codes.realm_label(db, target_realm)
    _audit(db, current_admin, "generate_registration_codes", "registration_code",
           created[0].id if created else None,
           {"count": request.count, "code_type": request.code_type, "days": days,
            "is_decoy": request.is_decoy, "target_username": target_username or None,
            "realm_id": target_realm, "reward_type": request.reward_type,
            "batch_id": batch_id, "batch_name": batch_name,
            "starts_at": request.starts_at.isoformat() if request.starts_at else None,
            "per_user_limit": per_user_limit})
    db.commit()

    if request.reward_type == codes.REWARD_BALANCE:
        gen_message = f"已生成 {len(created)} 个{type_name}（余额码，面额 ${balance_amount:.2f}）"
    else:
        gen_message = f"已生成 {len(created)} 个{type_name}（「{realm_name}」的会员）"
    return {
        "success": True,
        "message": gen_message,
        "realm_id": target_realm,
        "realm_name": realm_name,
        # 批次字段（2026-11-29 参数补全）：生成结果要能直接按批管理
        "batch_id": batch_id,
        "batch_name": batch_name,
        "starts_at": request.starts_at.isoformat() if request.starts_at else None,
        "per_user_limit": per_user_limit,
        "codes": [
            {"id": c.id, "code": c.code, "days_text": codes.format_days(days),
             "expires_at": c.expires_at.isoformat()}
            for c in created
        ],
    }


class CodeUpdateRequest(BaseModel):
    is_active: Optional[bool] = None
    note: Optional[str] = None
    # 改归属服：改之前先确认（这张码还没被用过才安全）
    realm_id: Optional[int] = None


@admin_ops_router.patch("/registration-codes/{code_id}")
def update_code(
    code_id: int,
    request: CodeUpdateRequest,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """修改卡码：启用 / 停用 / 备注"""
    code = db.query(models.RegistrationCode).filter(
        models.RegistrationCode.id == code_id
    ).first()
    if not code:
        raise HTTPException(status_code=404, detail="卡码不存在")

    if request.is_active is not None:
        code.is_active = request.is_active
    if request.note is not None:
        code.note = request.note or None
    if request.realm_id is not None and int(request.realm_id) != int(code.realm_id or 0):
        if not realms.get_realm(db, request.realm_id):
            raise HTTPException(status_code=400, detail=f"服不存在: #{request.realm_id}")
        if code.use_count:
            # 已核销的卡码换服会让「开通的是哪个服的会员」对不上账
            raise HTTPException(status_code=400, detail="该卡码已被使用，不能改归属服")
        code.realm_id = int(request.realm_id)
    db.commit()

    _audit(db, current_admin, "update_registration_code", "registration_code", code.id,
           {"is_active": code.is_active, "note": code.note, "realm_id": code.realm_id})
    db.commit()
    return {"success": True, "code": code_dto(db, code)}


@admin_ops_router.delete("/registration-codes/{code_id}")
def delete_code(
    code_id: int,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """删除卡码：已核销的保留审计只允许停用

    P0-2 修复：检查与删除必须是原子的（同 economy_delete_exchange_code）。
    用带 COALESCE(use_count,0)=0 条件的原子 DELETE，防并发核销穿透删除。
    """
    code_row = db.query(models.RegistrationCode.code).filter(
        models.RegistrationCode.id == code_id
    ).first()
    if not code_row:
        raise HTTPException(status_code=404, detail="卡码不存在")

    deleted = (
        db.query(models.RegistrationCode)
        .filter(
            models.RegistrationCode.id == code_id,
            func.coalesce(models.RegistrationCode.use_count, 0) == 0,
        )
        .delete(synchronize_session=False)
    )
    if deleted == 0:
        # 行存在但 use_count > 0：并发核销在我们前面检查后使用了它
        db.rollback()
        raise HTTPException(status_code=400, detail="该卡码已被使用，只能停用不能删除")

    _audit(db, current_admin, "delete_registration_code", "registration_code", code_id,
           {"code": code_row[0]})
    db.commit()
    return {"success": True, "message": "卡码已删除"}


@admin_ops_router.get("/registration-codes/whitelist-accounts")
def list_whitelist_accounts(
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """白名单账号名单：核销过白名单码的账号与三处永久状态（codes.whitelist_accounts）"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    return {"success": True, "accounts": codes.whitelist_accounts(db)}


@admin_ops_router.post("/registration-codes/whitelist-accounts/{user_id}/revoke")
def revoke_whitelist_account(
    user_id: int,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """回收某账号的永久资格（三处永久表示一并到期，有限期权益不动）"""
    row = codes.revoke_whitelist_account(db, user_id)
    if row is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    _audit(db, current_admin, "revoke_whitelist_account", "web_user", user_id,
           {"username": row["username"]})
    db.commit()
    return {"success": True, "account": row}


# ==================== 设备风控 ====================


@admin_ops_router.get("/devices/stats")
def device_stats(
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    request: Request = None,
):
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    cutoff = datetime.now() - timedelta(days=devices.ACTIVE_DEVICE_DAYS)
    total = db.query(func.count(models.UserDevice.id)).scalar() or 0
    active = db.query(func.count(models.UserDevice.id)).filter(
        models.UserDevice.is_blocked.is_(False),
        models.UserDevice.last_seen_at >= cutoff,
    ).scalar() or 0
    blocked = db.query(func.count(models.UserDevice.id)).filter(
        models.UserDevice.is_blocked.is_(True)
    ).scalar() or 0
    users = db.query(func.count(func.distinct(models.UserDevice.user_id))).scalar() or 0
    return {
        "total": int(total),
        "active_30d": int(active),
        "blocked": int(blocked),
        "users": int(users),
        "limit_per_user": devices.device_limit(db),
        "auto_evict": devices.device_auto_evict(db),
        "active_days": devices.ACTIVE_DEVICE_DAYS,
    }


@admin_ops_router.get("/devices")
def list_all_devices(
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    user_id: Optional[int] = None,
    keyword: str = "",
    only_blocked: bool = False,
    limit: int = 100,
    offset: int = 0,
    request: Request = None,
):
    """跨用户设备审查"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    query = db.query(models.UserDevice, models.WebUser).outerjoin(
        models.WebUser, models.WebUser.id == models.UserDevice.user_id
    )
    if user_id:
        query = query.filter(models.UserDevice.user_id == user_id)
    if only_blocked:
        query = query.filter(models.UserDevice.is_blocked.is_(True))

    kw = (keyword or "").strip()
    if kw:
        like = f"%{kw}%"
        query = query.filter(or_(
            models.UserDevice.device_id.ilike(like),
            models.UserDevice.name.ilike(like),
            models.UserDevice.client.ilike(like),
            models.UserDevice.ip.ilike(like),
            models.WebUser.username.ilike(like),
        ))

    total = query.count()
    rows = query.order_by(models.UserDevice.last_seen_at.desc()).offset(
        max(offset, 0)
    ).limit(min(max(limit, 1), 300)).all()

    cutoff = datetime.now() - timedelta(days=devices.ACTIVE_DEVICE_DAYS)
    items = []
    for device, user in rows:
        dto = devices.device_dto(device)
        dto["user_id"] = device.user_id
        dto["username"] = user.username if user else f"用户 #{device.user_id}"
        dto["is_user_active"] = bool(user.is_active) if user else False
        dto["is_online_recent"] = bool(
            device.last_seen_at is None or device.last_seen_at >= cutoff
        )
        items.append(dto)
    return {"total": total, "devices": items}


class DeviceBlockRequest(BaseModel):
    is_blocked: bool


@admin_ops_router.put("/devices/{device_id}")
def update_device(
    device_id: str,
    request: DeviceBlockRequest,
    user_id: int,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    http_request: Request = None,
):
    """封禁 / 解封设备（封禁同时吊销该设备令牌）"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(http_request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    device = db.query(models.UserDevice).filter(
        models.UserDevice.user_id == user_id,
        models.UserDevice.device_id == device_id,
    ).first()
    if not device:
        raise HTTPException(status_code=404, detail="设备不存在")

    # F-P1-8 修复：吊销令牌与封禁状态变更同事务。原先先 commit 封禁、再调
    # revoke_device_tokens（内部又 commit 一次）：吊销抛错时会留下"封禁已生效
    # 但令牌未吊销、审计缺失"的部分成功状态。这里内联 UPDATE，只在末尾提交一次。
    device.is_blocked = request.is_blocked
    if request.is_blocked:
        from backend.emby_server import models as em
        db.query(em.EmbyApiToken).filter(
            em.EmbyApiToken.user_id == user_id,
            em.EmbyApiToken.device_id == device_id,
        ).update({"is_revoked": True}, synchronize_session=False)

    _audit(db, current_admin, "update_device", "user_device", device.id,
           {"device_id": device_id, "user_id": user_id, "is_blocked": request.is_blocked})
    db.commit()
    return {
        "success": True,
        "message": "设备已封禁，该设备需重新登录且会被拒绝" if request.is_blocked else "设备已解封",
    }


@admin_ops_router.delete("/devices/{device_id}")
def delete_device(
    device_id: str,
    user_id: int,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """移除设备并吊销令牌（踢下线）"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    ok = devices.remove_device(db, user_id, device_id, revoke_tokens=True)
    if not ok:
        raise HTTPException(status_code=404, detail="设备不存在")
    _audit(db, current_admin, "remove_device", "user_device", None,
           {"device_id": device_id, "user_id": user_id})
    db.commit()


@admin_ops_router.delete("/emby-tokens/{token_id}")
def revoke_emby_token(
    token_id: int,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """阶段 3（#22）：单令牌吊销——管理端单独踢掉某一个兼容层令牌，
    不碰该用户其它令牌与门户 JWT 会话。令牌值只存哈希，响应不回传任何
    令牌材料，只回用户与设备标识。"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    from backend.emby_server import models as em

    row = db.query(em.EmbyApiToken).filter(em.EmbyApiToken.id == token_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="令牌不存在")
    ok = devices.revoke_single_token(db, row.user_id, token_id)
    if not ok:
        raise HTTPException(status_code=404, detail="令牌不存在")
    _audit(db, current_admin, "revoke_emby_token", "emby_api_token", token_id,
           {"user_id": row.user_id, "device_id": row.device_id})
    db.commit()
    return {"success": True, "user_id": row.user_id, "device_id": row.device_id}
    return {"success": True, "message": "设备已移除，对应客户端需重新登录"}


# ==================== 登录 / 安全日志 ====================


@admin_ops_router.get("/login-logs")
def list_login_logs(
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    username: str = "",
    ip: str = "",
    reason: str = "",
    success: Optional[bool] = None,
    limit: int = 100,
    offset: int = 0,
    request: Request = None,
):
    """登录与风控事件日志"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    query = db.query(models.LoginLog)
    kw = (username or "").strip()
    if kw:
        query = query.filter(models.LoginLog.username.ilike(f"%{kw}%"))
    ip_kw = (ip or "").strip()
    if ip_kw:
        query = query.filter(models.LoginLog.ip.ilike(f"%{ip_kw}%"))
    if reason:
        query = query.filter(models.LoginLog.reason == reason)
    if success is not None:
        query = query.filter(models.LoginLog.success.is_(success))

    total = query.count()
    rows = query.order_by(models.LoginLog.created_at.desc()).offset(
        max(offset, 0)
    ).limit(min(max(limit, 1), 300)).all()

    day_ago = datetime.now() - timedelta(hours=24)
    failed_24h = db.query(func.count(models.LoginLog.id)).filter(
        models.LoginLog.success.is_(False),
        models.LoginLog.created_at >= day_ago,
    ).scalar() or 0
    risk_24h = db.query(func.count(models.LoginLog.id)).filter(
        models.LoginLog.reason.in_(["device_limit", "decoy_code"]),
        models.LoginLog.created_at >= day_ago,
    ).scalar() or 0

    return {
        "total": total,
        "summary": {"failed_24h": int(failed_24h), "risk_24h": int(risk_24h)},
        "reasons": [{"value": k, "label": v} for k, v in authlog.REASONS.items()],
        "logs": [
            {
                "id": r.id,
                "user_id": r.user_id,
                "username": r.username,
                "ip": r.ip,
                "region": r.region or "",
                "user_agent": r.user_agent,
                "success": bool(r.success),
                "reason": r.reason,
                "reason_label": authlog.REASONS.get(r.reason or "", r.reason or "-"),
                "detail": r.detail,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
    }


class LogPurgeRequest(BaseModel):
    days: Optional[int] = Field(default=None, ge=0, le=3650)


@admin_ops_router.post("/login-logs/purge")
def purge_login_logs(
    request: LogPurgeRequest,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    http_request: Request = None,
):
    """按保留天数清理日志（days=0 清空）"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(http_request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    if request.days == 0:
        deleted = int(db.query(models.LoginLog).delete(synchronize_session=False) or 0)
        db.commit()
    else:
        deleted = authlog.purge_old(db, request.days)

    _audit(db, current_admin, "purge_login_logs", "login_log", None,
           {"days": request.days, "deleted": deleted})
    db.commit()
    return {"success": True, "message": f"已清理 {deleted} 条日志", "deleted": deleted}


# ==================== 防共享：跨城市轨迹 + 同播检测（v2.43.0） ====================
#
# 判定与处置逻辑都在 ``backend/share_guard.py``；这里只做三件事：读策略与事件、
# 写策略、清理事件。两处写端点都写审计——「谁把自动停用打开了」必须是可追溯的，
# 否则一个被误伤的用户没地方说理。


@admin_ops_router.get("/share-guard")
def get_share_guard(
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    kind: str = "",
    limit: int = 100,
    offset: int = 0,
    request: Request = None,
):
    """防共享策略 + 事件流水 + 近 24h 概览（只读，运营与只读角色都能看）

    只列**判定**：基线行（``is_baseline``，只是「这个账号现在在 X 城」）是判定算法
    自己的记忆，不是异常。它留在库里（判定要靠它记住上一次的城市），但不进这一页——
    否则列表里绝大多数是「用户还在原地」，概览数字也会被它冲高到失去意义。
    """
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    query = db.query(models.ShareGuardEvent).filter(
        models.ShareGuardEvent.is_baseline.is_(False)
    )
    if kind in (share_guard.KIND_TRAVEL, share_guard.KIND_CONCURRENT):
        query = query.filter(models.ShareGuardEvent.kind == kind)

    total = query.count()
    rows = (
        query.order_by(models.ShareGuardEvent.created_at.desc())
        .offset(max(offset, 0))
        .limit(min(max(limit, 1), 300))
        .all()
    )
    day_ago = datetime.now() - timedelta(hours=24)
    _recent = (
        models.ShareGuardEvent.created_at >= day_ago,
        models.ShareGuardEvent.is_baseline.is_(False),
    )
    travel_24h = db.query(func.count(models.ShareGuardEvent.id)).filter(
        *_recent, models.ShareGuardEvent.kind == share_guard.KIND_TRAVEL,
    ).scalar() or 0
    concurrent_24h = db.query(func.count(models.ShareGuardEvent.id)).filter(
        *_recent, models.ShareGuardEvent.kind == share_guard.KIND_CONCURRENT,
    ).scalar() or 0
    enforced_24h = db.query(func.count(models.ShareGuardEvent.id)).filter(
        *_recent, models.ShareGuardEvent.action == "enforce",
    ).scalar() or 0

    return {
        "success": True,
        "policy": share_guard.policy_payload(db),
        "summary": {
            "total": int(total),
            "travel_24h": int(travel_24h),
            "concurrent_24h": int(concurrent_24h),
            "enforced_24h": int(enforced_24h),
        },
        "kinds": [
            {"value": "", "label": "全部"},
            {"value": share_guard.KIND_TRAVEL, "label": share_guard.KIND_LABELS[share_guard.KIND_TRAVEL]},
            {"value": share_guard.KIND_CONCURRENT, "label": share_guard.KIND_LABELS[share_guard.KIND_CONCURRENT]},
        ],
        "events": [share_guard.event_dto(row) for row in rows],
    }


class ShareGuardPolicyRequest(BaseModel):
    policy: dict


@admin_ops_router.put("/share-guard/policy")
def update_share_guard_policy(
    payload: ShareGuardPolicyRequest,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """写回防共享策略（只认白名单里的键，非法值保持原值不动）

    不静默降级：写入后返回**真实生效值**，前端照它回填，不自己猜。
    """
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    applied = share_guard.write_policy(db, payload.policy)
    _audit(db, current_admin, "share_guard_policy_update", "system", None, applied)
    db.commit()
    return {
        "success": True,
        "applied": applied,
        "policy": share_guard.policy_payload(db),
    }


class ShareGuardPurgeRequest(BaseModel):
    days: Optional[int] = Field(default=None, ge=0, le=3650)


@admin_ops_router.post("/share-guard/purge")
def purge_share_guard_events(
    payload: ShareGuardPurgeRequest,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """清理防共享事件（days=0 = 清空全部）"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    if payload.days == 0:
        deleted = int(db.query(models.ShareGuardEvent).delete(synchronize_session=False) or 0)
        db.commit()
    else:
        deleted = share_guard.purge_old(db, payload.days)

    _audit(db, current_admin, "purge_share_guard_events", "share_guard_event", None,
           {"days": payload.days, "deleted": deleted})
    db.commit()
    return {"success": True, "message": f"已清理 {deleted} 条防共享事件", "deleted": deleted}


# ==================== 访问拦截：UA 关键词 + IP 归属地 ====================
#
# 判定逻辑在 ``backend/access_guard.py``，这里只做存取。写端点写审计——
# 「谁把屏蔽打开了」必须可追溯：这一页的两个开关一旦打开就会**直接影响所有人
# 的访问**，而误配的表现是「用户打不开站」，事后很难自己想起来。


@admin_ops_router.get("/access-guard")
def get_access_guard(
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """当前访问拦截策略（只读，运营与只读角色都能看）"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    return {"success": True, "policy": access_guard.policy_payload(db)}


class AccessGuardPolicyRequest(BaseModel):
    policy: dict


@admin_ops_router.put("/access-guard/policy")
def update_access_guard_policy(
    payload: AccessGuardPolicyRequest,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """写回访问拦截策略（只认白名单里的键，非法值保持原值不动）

    不静默降级：返回**真实生效值**，前端照它回填。
    """
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    applied = access_guard.write_policy(db, payload.policy)
    _audit(db, current_admin, "access_guard_policy_update", "system", None, applied)
    db.commit()
    return {
        "success": True,
        "applied": applied,
        "policy": access_guard.policy_payload(db),
    }


class AccessGuardPreviewRequest(BaseModel):
    ip: str = ""
    user_agent: str = ""


@admin_ops_router.post("/access-guard/preview")
def preview_access_guard(
    payload: AccessGuardPreviewRequest,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """用当前规则试跑一个样本 IP / UA，**不拦截任何东西**。

    开「只允许国内」这类规则之前先拿自己的 IP 跑一遍，比开完发现进不来
    再去改配置要安全得多。
    """
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    _audit(db, current_admin, "access_guard_preview", "system", None,
           {"ip": payload.ip, "user_agent": payload.user_agent[:200]})
    db.commit()
    return {
        "success": True,
        "result": access_guard.preview(
            db, ip=payload.ip, user_agent=payload.user_agent
        ),
    }


# ==================== 媒体库可见范围（v2.43.0） ====================
#
# 两层规则（服务器默认范围 + 指定用户覆盖）与判定逻辑都在
# ``backend/library_scope.py``；这里只做读写与审计。
#
# 写端点**不静默失败**：启用时一个库都没选属于配置错误，
# ``library_scope`` 会抛 ``ValueError``，这里转 400 报给前端——
# 悄悄把配置存成「谁也看不见」比报错危险得多。


class LibraryScopeDefaultRequest(BaseModel):
    enabled: bool = False
    library_ids: list[int] = Field(default_factory=list)


@admin_ops_router.get("/library-scope")
def get_library_scope(
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """媒体库可见范围：默认范围 + 逐用户覆盖 + 可选库与用户（只读）"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    payload = library_scope.policy_payload(db)
    return {"success": True, **payload}


@admin_ops_router.put("/library-scope")
def update_library_scope_default(
    request: LibraryScopeDefaultRequest,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    http_request: Request = None,
):
    """保存服务器默认范围"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(http_request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    try:
        applied = library_scope.write_default(db, request.enabled, request.library_ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _audit(db, current_admin, "update_library_scope_default", "system", None, applied)
    db.commit()
    return {"success": True, "applied": applied,
            "policy": library_scope.policy_payload(db)}


class LibraryScopeUserRequest(BaseModel):
    enabled: bool = False
    library_ids: list[int] = Field(default_factory=list)


@admin_ops_router.put("/library-scope/users/{user_id}")
def update_library_scope_user(
    user_id: int,
    request: LibraryScopeUserRequest,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    http_request: Request = None,
):
    """保存某个用户的单独覆盖（``enabled=false`` = 恢复跟随服务器默认）"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(http_request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    target = db.query(models.WebUser).filter(models.WebUser.id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="用户不存在")
    try:
        applied = library_scope.write_user_override(
            db, user_id, request.enabled, request.library_ids
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _audit(db, current_admin, "update_library_scope_user", "user", user_id,
           {**applied, "username": target.username})
    db.commit()
    return {"success": True, "applied": applied,
            "policy": library_scope.policy_payload(db)}


@admin_ops_router.delete("/library-scope/users/{user_id}")
def delete_library_scope_user(
    user_id: int,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """删掉某个用户的覆盖 = 彻底回到跟随默认"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    applied = library_scope.remove_user_override(db, user_id)
    _audit(db, current_admin, "remove_library_scope_user", "user", user_id, applied)
    db.commit()
    return {"success": True, "applied": applied,
            "policy": library_scope.policy_payload(db)}


# ==================== 邀请码管理（v2.44.0 第一阶段） ====================
#
# 用户自己的那张码（``GET /api/user/invite/my-code``）照旧自动建，不受影响；
# 这里是**管理员维度**的批量生成 / 改配 / 作废，回答的是
# 「我发出去的那一堆渠道码现在用到哪一步了」。
#
# 次数、有效天数、白名单、奖励都是每码一份，不写死：0 次数 = 不限，0 天 = 永不过期，
# 白名单空 = 不限，奖励 0 = 跟随全局配置（与升级前行为一致）。判定逻辑在
# ``apply_invitation``，这里只管生与改，两处口径必须一致。


def _inv_code_state(code: models.InvitationCode, now: datetime) -> str:
    if not code.is_active:
        return "revoked"
    if code.expires_at and code.expires_at < now:
        return "expired"
    if code.max_uses and (code.use_count or 0) >= code.max_uses:
        return "used_up"
    return "active"


INV_CODE_STATE_LABELS = {
    "active": "可用",
    "used_up": "已用完",
    "expired": "已过期",
    "revoked": "已作废",
}


def _inv_code_dto(code: models.InvitationCode, owner: str, now: datetime) -> dict:
    whitelist = [w.strip() for w in (code.whitelist or "").split(",") if w.strip()]
    state = _inv_code_state(code, now)
    days_left = None
    if code.expires_at:
        days_left = max(0, int((code.expires_at - now).total_seconds() // 86400))
    return {
        "id": code.id,
        "code": code.code,
        "owner_user_id": code.user_id,
        "owner_username": owner,
        "max_uses": int(code.max_uses or 0),
        "use_count": int(code.use_count or 0),
        # None = 不限次数（前端显示「不限」，不要显示 0）
        "remaining": (None if not code.max_uses
                      else max(0, int(code.max_uses) - int(code.use_count or 0))),
        "whitelist": whitelist,
        "is_active": bool(code.is_active),
        "state": state,
        "state_label": INV_CODE_STATE_LABELS.get(state, state),
        "expires_at": code.expires_at.isoformat() if code.expires_at else None,
        "expires_days_left": days_left,
        # 本码专属奖励（历史字段：积分奖励已下线、推广奖励已于 2026-11-29 删除，发放侧不再读取）
        "reward_points": int(code.reward_points or 0),
        "created_at": code.created_at.isoformat() if code.created_at else None,
        # 批次字段对齐（2026-11-29）：与卡码同口径，存量行为 NULL
        "batch_id": getattr(code, "batch_id", None),
        "batch_name": getattr(code, "batch_name", None),
    }


def _normalize_whitelist(raw: str) -> str:
    """逗号/空格/换行分隔 → 去重小写逗号串（存储口径，与 apply_invitation 一致）"""
    seen: list[str] = []
    for chunk in (raw or "").replace("，", ",").replace("\n", ",").split(","):
        name = chunk.strip().lower()
        if name and name not in seen:
            seen.append(name)
    return ",".join(seen)[:2000]


class InvitationCodeGenerateRequest(BaseModel):
    owner_user_id: int = Field(..., ge=1)
    count: int = Field(default=1, ge=1, le=200)
    max_uses: int = Field(default=100, ge=0, le=100000)
    expires_days: int = Field(default=0, ge=0, le=3650)
    whitelist: str = ""
    # 批次命名（2026-11-29 字段对齐）：整批共用，与卡码 batch_name 同口径
    batch_name: str = Field(default="", max_length=100)
    # 本批码的专属奖励（积分，历史字段）：积分奖励已随货币下线、
    # 推广奖励已于 2026-11-29 整套删除，发放侧不再读取；保留字段仅为存量码兼容
    reward_points: Optional[int] = Field(default=None, ge=0, le=1000000)


@admin_ops_router.post("/invitation-codes")
def generate_invitation_codes(
    request: InvitationCodeGenerateRequest,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    http_request: Request = None,
):
    """批量生成：一次给某个用户发 N 张同规格的渠道码"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(http_request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    owner = db.query(models.WebUser).filter(
        models.WebUser.id == request.owner_user_id
    ).first()
    if not owner:
        raise HTTPException(status_code=404, detail="归属用户不存在")

    expires_at = (datetime.now() + timedelta(days=request.expires_days)
                  if request.expires_days > 0 else None)
    whitelist = _normalize_whitelist(request.whitelist)
    batch_reward = int(request.reward_points or 0)
    # 批次字段对齐（2026-11-29）：一次生成整批共用一个 batch_id（与卡码
    # 同一生成器），只落字段、不改邀请业务语义。
    inv_batch_id = codes.new_batch_id()
    inv_batch_name = (request.batch_name or "").strip() or None

    created = []
    for _ in range(request.count):
        # _generate_invite_code 自己会循环到库/会话里都不撞号为止（本批 pending
        # 行会被 autoflush 出来，所以批内也不会重号），这里不必再兜一层
        created.append(models.InvitationCode(
            code=_generate_invite_code(db),
            user_id=owner.id,
            max_uses=request.max_uses,
            use_count=0,
            reward_points=batch_reward,
            expires_at=expires_at,
            is_active=True,
            whitelist=whitelist,
            batch_id=inv_batch_id,
            batch_name=inv_batch_name,
        ))
    # 并发撞号重试：两批请求同时生成同码时，唯一索引拦下其中一批；回滚后重生成
    # 本批码号再试一次（同会话撞号 _generate_invite_code 已防住，防的是跨会话）
    for _attempt in range(2):
        try:
            db.add_all(created)
            db.commit()
            break
        except IntegrityError:
            db.rollback()
            for row in created:
                row.code = _generate_invite_code(db)
    else:
        raise HTTPException(status_code=500, detail="邀请码生成失败，请重试")
    for row in created:
        db.refresh(row)

    _audit(db, current_admin, "generate_invitation_codes", "invitation_code",
           created[0].id if created else None,
           {"count": len(created), "owner_user_id": owner.id,
            "max_uses": request.max_uses, "expires_days": request.expires_days,
            "reward_points": batch_reward,
            "whitelist": whitelist or None,
            "batch_id": inv_batch_id, "batch_name": inv_batch_name})
    db.commit()

    now = datetime.now()
    return {
        "success": True,
        "message": f"已为「{owner.username}」生成 {len(created)} 个邀请码",
        "batch_id": inv_batch_id,
        "batch_name": inv_batch_name,
        "codes": [_inv_code_dto(c, owner.username, now) for c in created],
    }


class InvitationCodeUpdateRequest(BaseModel):
    max_uses: Optional[int] = Field(default=None, ge=0, le=100000)
    # None = 不改；0 = 改成永不过期；>0 = 从现在起 N 天
    expires_days: Optional[int] = Field(default=None, ge=0, le=3650)
    whitelist: Optional[str] = None
    is_active: Optional[bool] = None
    # None = 不改；0 = 改回跟随全局配置；>0 = 本码专属奖励
    reward_points: Optional[int] = Field(default=None, ge=0, le=1000000)


@admin_ops_router.put("/invitation-codes/{code_id}")
def update_invitation_code(
    code_id: int,
    request: InvitationCodeUpdateRequest,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    http_request: Request = None,
):
    """改邀请码：次数 / 有效天数 / 白名单 / 启停"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(http_request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    code = db.query(models.InvitationCode).filter(
        models.InvitationCode.id == code_id
    ).first()
    if not code:
        raise HTTPException(status_code=404, detail="邀请码不存在")

    before = {"max_uses": int(code.max_uses or 0), "is_active": bool(code.is_active),
              "expires_at": code.expires_at.isoformat() if code.expires_at else None,
              "reward_points": int(code.reward_points or 0),
              "whitelist": code.whitelist or ""}

    if request.max_uses is not None:
        # 不能改到已用次数之下：否则码立即变"已用完"状态——与改优惠券的
        # active_use_count 守卫同一口径（见 coupons_admin.update_coupon）
        used = int(code.use_count or 0)
        if int(request.max_uses) < used:
            raise HTTPException(
                status_code=400,
                detail=f"该邀请码已有 {used} 次使用，总次数不能低于这个数",
            )
        code.max_uses = request.max_uses
    if request.expires_days is not None:
        code.expires_at = (datetime.now() + timedelta(days=request.expires_days)
                           if request.expires_days > 0 else None)
    if request.whitelist is not None:
        code.whitelist = _normalize_whitelist(request.whitelist)
    if request.is_active is not None:
        code.is_active = request.is_active
    if request.reward_points is not None:
        code.reward_points = int(request.reward_points)
    db.commit()

    _audit(db, current_admin, "update_invitation_code", "invitation_code", code.id,
           {"before": before,
            "after": {"max_uses": int(code.max_uses or 0),
                      "is_active": bool(code.is_active),
                      "expires_at": code.expires_at.isoformat() if code.expires_at else None,
                      "reward_points": int(code.reward_points or 0),
                      "whitelist": code.whitelist or ""}})
    db.commit()
    owner = db.query(models.WebUser).filter(models.WebUser.id == code.user_id).first()
    return {"success": True, "code": _inv_code_dto(code, owner.username if owner else "", datetime.now())}


class InvitationCodeRevokeRequest(BaseModel):
    ids: list[int] = Field(default_factory=list, min_length=1, max_length=500)


@admin_ops_router.post("/invitation-codes/revoke")
def revoke_invitation_codes(
    request: InvitationCodeRevokeRequest,
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    http_request: Request = None,
):
    """批量作废：只翻 is_active，不删行——已经产生的邀请关系还指着这些码"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(http_request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    rows = db.query(models.InvitationCode).filter(
        models.InvitationCode.id.in_(request.ids)
    ).all()
    for row in rows:
        row.is_active = False
    db.commit()

    _audit(db, current_admin, "revoke_invitation_codes", "invitation_code", None,
           {"ids": [r.id for r in rows], "count": len(rows)})
    db.commit()
    return {"success": True, "message": f"已作废 {len(rows)} 个邀请码", "count": len(rows)}


@admin_ops_router.get("/invitation-codes")
def list_invitation_codes(
    current_admin: models.WebUser = Depends(get_current_admin),
    db: Session = Depends(get_db),
    keyword: str = "",
    owner_user_id: Optional[int] = None,
    state: str = "",
    batch_id: str = "",
    limit: int = 100,
    offset: int = 0,
    request: Request = None,
):
    """邀请码列表（关键字 / 归属人 / 状态 / 批次筛选 + 使用情况汇总）"""
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    query = db.query(models.InvitationCode)
    if owner_user_id:
        query = query.filter(models.InvitationCode.user_id == owner_user_id)
    if batch_id:
        # 按批筛选（2026-11-29 字段对齐）：与卡码 list 同口径精确匹配
        query = query.filter(models.InvitationCode.batch_id == batch_id)
    kw = (keyword or "").strip().lower()
    if kw:
        query = query.filter(models.InvitationCode.code.ilike(f"%{kw}%"))

    now = datetime.now()
    # F-P1-7：状态过滤与统计下推 SQL（原全量 .all() 后内存过滤/统计/切片）。
    # 口径与 _inv_code_state 一致：revoked=停用；expired=过期；used_up=用完；其余 active。
    inv_state = case(
        (models.InvitationCode.is_active.isnot(True), "revoked"),
        (
            and_(
                models.InvitationCode.expires_at.isnot(None),
                models.InvitationCode.expires_at < now,
            ),
            "expired",
        ),
        (
            and_(
                models.InvitationCode.max_uses.isnot(None),
                models.InvitationCode.max_uses > 0,
                func.coalesce(models.InvitationCode.use_count, 0)
                >= models.InvitationCode.max_uses,
            ),
            "used_up",
        ),
        else_="active",
    )
    if state:
        if state not in INV_CODE_STATE_LABELS:
            raise HTTPException(status_code=400, detail=f"未知状态：{state}")
        query = query.filter(inv_state == state)
    # 本接口历史上限 300，保持不变；只修"读全量"问题
    limit, offset = pagination_params(limit, offset, default_limit=100, max_limit=300)

    # 汇总在过滤后的集合上统计（GROUP BY 状态），与原语义一致
    summary = {key: 0 for key in INV_CODE_STATE_LABELS}
    summary["total"] = 0
    summary["uses"] = 0
    for r in (
        query.with_entities(
            inv_state.label("st"),
            func.count().label("n"),
            func.sum(func.coalesce(models.InvitationCode.use_count, 0)).label("uses"),
        )
        .group_by(inv_state)
        .all()
    ):
        if r.st in summary:
            summary[r.st] = int(r.n or 0)
        summary["total"] += int(r.n or 0)
        summary["uses"] += int(r.uses or 0)

    page_rows = (
        query.order_by(models.InvitationCode.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    owner_ids = {r.user_id for r in page_rows}
    owners = (
        {
            u.id: u.username
            for u in db.query(models.WebUser)
            .filter(models.WebUser.id.in_(list(owner_ids) or [-1]))
            .all()
        }
        if owner_ids
        else {}
    )
    page = [
        _inv_code_dto(r, owners.get(r.user_id, f"用户 #{r.user_id}"), now)
        for r in page_rows
    ]
    return {
        "success": True,
        "total": summary["total"],
        "summary": summary,
        "states": [{"value": "", "label": "全部"}] + [
            {"value": k, "label": v} for k, v in INV_CODE_STATE_LABELS.items()
        ],
        "codes": page,
    }


__all__ = ["admin_ops_router"]
