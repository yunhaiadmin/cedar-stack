"""
邀请返利 API（统一后端）

端点（前缀 /api/user/invite）：
- GET  /config          邀请规则（开关）——公开
- GET  /my-code         我的邀请码（自动生成），含统计
- GET  /records         我邀请的记录
- GET  /trial-codes     我生成的福利试用码 + 福利资格（改版：生成码机制）
- POST /trial-codes     生成一张福利试用码（生成即占当月次数）
- POST /trial-codes/claim 凭福利码领取试用（注册钩子同路径）
- apply_invitation      供注册流程调用的内部函数（只落关系，不再发积分）
"""
from __future__ import annotations

import logging
import secrets
import string
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from backend import models
from backend.integrations.store import switch_env_value as _switch_env_value
from backend.database import get_db
from backend.api.user import get_current_user
from backend import go_biz

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/user/invite", tags=["用户端-邀请返利"])

CODE_ALPHABET = string.ascii_uppercase + string.digits


def _generate_invite_code(db: Session) -> str:
    """生成不冲突的邀请码（6 位，2026-11-18 对齐友站码面）。

    只影响新生成：存量 8 位码按字符串等值查（apply_invitation 同口径），
    继续有效，不做迁移。
    """
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
        if not db.query(models.InvitationCode).filter(
            models.InvitationCode.code == code
        ).first():
            return code


def _mask_invite_code(code_str: str | None) -> str:
    """邀请码掩码（A-128：日志只许记掩码，不许记原文）。

    只露首尾各 1 位：36 字母码露首尾各 2 位会把候选空间压掉两位指数、
    对无鉴权注册口过于友好；露首尾各 1 位时 6 位码剩 36^4、存量 8 位码
    剩 36^6，配合注册口限流与 user id / 时间戳仍可定位到具体一次注册尝试。
    短码（≤2 位）直接全掩。
    """
    s = (code_str or "").strip()
    if not s:
        return ""
    if len(s) <= 2:
        return "****"
    return f"{s[0]}{'*' * (len(s) - 2)}{s[-1]}"


def _get_config(db: Session, key: str, default: str) -> str:
    # A 类摘面板开关（2026-10-21）：env 显式设置即接管，口径见 integrations.store
    _env_v = _switch_env_value(key)
    if _env_v is not None:
        return _env_v
    config = db.query(models.SystemConfig).filter(models.SystemConfig.key == key).first()
    return config.value if config and config.value is not None else default


def _get_int_config(db: Session, key: str, default: int) -> int:
    try:
        return int(_get_config(db, key, str(default)))
    except (TypeError, ValueError):
        return default


def _get_bool_config(db: Session, key: str, default: bool) -> bool:
    return _get_config(db, key, "true" if default else "false").strip().lower() == "true"


def get_invite_config(db: Session) -> dict:
    """邀请配置全貌：总开关 + 返利口径 + 福利试用口径（均为配置键现读）。

    能量/积分奖励已随货币下线（2026-11-13）；钱包时代（2026-11-14）起：
    返利按 invite_rebate 的模式/比例/分档键计提进钱包，福利邀请按
    invite_trial 的天数/门槛/月次数键走「邀请人生成码、好友凭码
    领取」的发放路径（2026-11-15 改版）。邀请页的规则文案由前端按
    这份配置生成，数字不在代码里写死。
    """
    from backend import invite_rebate, invite_trial

    return {
        "enabled": _get_bool_config(db, "invitation_enabled", True),
        "rebate": invite_rebate.config_snapshot(db),
        "trial": invite_trial.config(db),
    }


def _mask_username(name: str | None) -> str:
    """用户名脱敏（邀请记录/返利明细展示用）：露首尾、中间打码。

    邀请人只需要认得出「是哪位好友」，不需要完整用户名（隐私口径与
    机器人查人卡一致：最小披露）。注销用户统一显示「已注销」。
    """
    s = (name or "").strip()
    if not s:
        return "已注销"
    if len(s) == 1:
        return "*"
    if len(s) == 2:
        return f"{s[0]}*"
    return f"{s[0]}***{s[-1]}"


def _claim_invitation_use(db: Session, code: models.InvitationCode, now: datetime) -> bool:
    """**原子占位**一次邀请码消耗：抢不到（已停用 / 过期 / 用尽）返回 False。

    「先读 use_count 判断、再写 use_count + 1」是读-改-写：同一张 max_uses=2 的邀请码
    被多个注册请求同时提交时，各方都读到 use_count < 2，于是都发奖、都写回 +1——
    超发（发奖数超过 max_uses）且丢更新（写回互相覆盖）。与兑换码 claim_code 同一写法：
    条件 UPDATE 把"是否可用"表达完整，只有仍然可用的那一行会被 +1，并发下第二个请求
    拿到 rowcount=0，直接拒绝。**不提交**——占位与发奖必须同一个事务，调用方提交前
    崩溃时两者一起回滚，不会留下"占了名额但没发奖"。
    """
    claimed = (
        db.query(models.InvitationCode)
        .filter(
            models.InvitationCode.id == code.id,
            models.InvitationCode.is_active.is_(True),
            or_(
                models.InvitationCode.expires_at.is_(None),
                models.InvitationCode.expires_at > now,
            ),
            or_(
                models.InvitationCode.max_uses.is_(None),
                models.InvitationCode.max_uses == 0,
                func.coalesce(models.InvitationCode.use_count, 0)
                < models.InvitationCode.max_uses,
            ),
        )
        .update(
            {models.InvitationCode.use_count:
             func.coalesce(models.InvitationCode.use_count, 0) + 1},
            synchronize_session=False,
        )
    )
    if not claimed:
        return False
    # 注意：不要在这里手写 `code.use_count += 1`。
    # bulk UPDATE 用的是 synchronize_session=False，session 里的 code 实例保持干净；
    # 一旦给它赋值就会变脏，后续 flush 会把这个"读时旧值 +1"的 stale 值写回 DB，
    # 把并发下其它事务刚 +1 好的计数值覆盖掉——正是本修复要消灭的丢更新。
    # 本函数之后没有任何逻辑再读 code.use_count，
    # 所以实例保持未同步是最安全的。
    return True


def apply_invitation(db: Session, user: models.WebUser, invite_code: str) -> dict:
    """注册流程调用：应用邀请码，写邀请记录。失败静默（不阻塞注册）"""
    config = get_invite_config(db)
    if not config["enabled"] or not invite_code:
        return {"applied": False}

    code_str = invite_code.strip().upper()
    code = db.query(models.InvitationCode).filter(
        models.InvitationCode.code == code_str,
        models.InvitationCode.is_active == True,  # noqa: E712
    ).first()
    if not code or code.user_id == user.id:
        return {"applied": False}
    if code.max_uses and code.use_count >= code.max_uses:
        return {"applied": False}

    now = datetime.now()
    if code.expires_at and code.expires_at < now:
        return {"applied": False}

    # 白名单（可选）：内测码 / 渠道码只给指定的人用。空名单 = 不限，
    # 所以存量邀请码行为完全不变。
    if (code.whitelist or "").strip():
        allowed = {w.strip().lower() for w in code.whitelist.split(",") if w.strip()}
        if (user.username or "").strip().lower() not in allowed:
            logger.info("邀请码白名单未命中，跳过: code_id=%s user=%s", code.id, user.id)
            return {"applied": False}

    inviter = db.query(models.WebUser).filter(
        models.WebUser.id == code.user_id
    ).first()
    if not inviter:
        return {"applied": False}

    # 推广者停用（AFF 后台，2026-11-20）：被停用的推广者，其邀请码
    # 不再接受新注册绑定。注册主流程对邀请失败历来静默（不阻塞注册），
    # 明确文案落在返回值 reason/message 与日志里；拒绝发生在占位之前，
    # 不消耗码名额。已建立的邀请关系与已入账返利不受影响。
    from backend import invite_promoter

    if invite_promoter.is_disabled(db, inviter.id):
        logger.info("邀请码所属推广者已停用，拒绝绑定: inviter=%s code_id=%s",
                    inviter.id, code.id)
        return {"applied": False, "reason": "inviter_disabled",
                "message": "该邀请码已被停用，无法使用"}

    # 幂等：同一个被邀请人只能建立一次关系（重试/重复调用不得重复发奖）
    existing = db.query(models.InvitationRecord).filter(
        models.InvitationRecord.invitee_id == user.id
    ).first()
    if existing:
        logger.info("邀请关系已存在，跳过重复发奖: invitee=%s", user.id)
        return {"applied": False}

    # P0 原子占位：把"读 use_count 判断 + 写 use_count+1"合成一次条件 UPDATE。
    # 读检查（上面那行 max_uses 判断）只是快速失败；真正的名额以这一次 UPDATE 为准，
    # 并发下抢不到名额的直接拒绝，不会走到后面的发奖。占位失败整体回滚，不留半截状态。
    if not _claim_invitation_use(db, code, now):
        db.rollback()
        logger.info("邀请码名额并发占位失败: code_id=%s user=%s", code.id, user.id)
        return {"applied": False}

    # 记录邀请关系（reward_points 恒 0：邀请人奖励「推广奖励」已于
    # 2026-11-29 整套删除；邀请人的回报只剩好友付费返利，见 invite_rebate）
    record = models.InvitationRecord(
        inviter_id=inviter.id,
        invitee_id=user.id,
        code_id=code.id,
        reward_points=0,
    )
    db.add(record)
    inviter_reward = 0

    try:
        # 唯一索引 invitee_id 兜底：并发重复调用时让冲突在此暴露并整体回滚，
        # 不会出现「发了奖但没有关系记录」
        db.flush()
    except IntegrityError:
        db.rollback()
        logger.info("邀请关系并发重复，已回滚: invitee=%s", user.id)
        return {"applied": False}
    except OperationalError:
        # 数据库写锁竞争（SQLite 读写事务升级失败）：整体回滚，不留下半截发奖
        db.rollback()
        logger.warning("邀请发奖遇到写锁竞争，已回滚: invitee=%s", user.id)
        return {"applied": False}

    # 福利试用（2026-11-15 改版）：邀请注册**不再自动发试用**——发放
    # 改走福利码领取（邀请人主动生成码、好友凭码领取，见 invite_trial
    # 的 generate/claim 与注册端点的 trial_code 领取钩子）。本函数只
    # 建邀请关系。

    logger.info("邀请关系建立: inviter=%s invitee=%s code_id=%s",
                inviter.id, user.id, code.id)
    return {
        "applied": True,
        "inviter_id": inviter.id,
        "inviter_reward": inviter_reward,
    }


# ==================== Endpoints ====================

class InviteConfigResponse(BaseModel):
    enabled: bool
    rebate: dict = {}
    trial: dict = {}


@router.get("/config", response_model=InviteConfigResponse)
async def invite_config(db: Session = Depends(get_db)):
    return InviteConfigResponse(**get_invite_config(db))


def _active_code(db: Session, user_id: int):
    return db.query(models.InvitationCode).filter(
        models.InvitationCode.user_id == user_id,
        models.InvitationCode.is_active == True,  # noqa: E712
    ).first()


def _create_self_code(db: Session, user: models.WebUser) -> models.InvitationCode:
    """生成一张自助邀请码并提交（撞号重试一次）。"""
    # 自助码恒写 reward_points=0：语义是「跟随全局配置」（r31 起 reward_points
    # 是本码专属奖励字段，>0 才覆盖全局；自助码不该冻结生成时的配置快照）。
    # 撞号重试：极低概率下两个并发请求生成了同码，唯一索引拦下后重生成一次。
    created = None
    for _attempt in range(2):
        created = models.InvitationCode(
            code=_generate_invite_code(db),
            user_id=user.id,
            reward_points=0,
        )
        db.add(created)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            logger.info("邀请码并发撞号，已重生成重试: user=%s", user.id)
            created = None
            continue
        break
    if created is None or created.id is None:
        raise HTTPException(status_code=500, detail="邀请码生成失败，请重试")
    db.refresh(created)
    return created


def _my_code_payload(db: Session, current_user: models.WebUser) -> dict:
    from backend import invite_rebate, invite_trial

    code = _active_code(db, current_user.id)
    if not code:
        code = _create_self_code(db, current_user)

    invited_count = db.query(models.InvitationRecord).filter(
        models.InvitationRecord.inviter_id == current_user.id
    ).count()
    totals = invite_rebate.totals_for_inviter(db, current_user.id)

    return {
        "code": code.code,
        "use_count": code.use_count or 0,
        "max_uses": code.max_uses,
        "invited_count": invited_count,
        "username": current_user.username,
        "config": get_invite_config(db),
        "rebate_totals": {
            "credited": f"{totals['credited']:.2f}",
            "pending": f"{totals['pending']:.2f}",
            "count": totals["count"],
        },
        "welfare": invite_trial.welfare_status(db, current_user),
    }


@router.get("/my-code")
def my_code(
    current_user: models.WebUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """我的邀请码（没有则自动生成）+ 邀请统计 + 返利汇总 + 福利资格"""
    # Go biz 灰度·econ 分面（G8）：鉴权依赖已跑完，命中灰度 → Go 组装；
    # 未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_user, db, face="econ")
    if _fwd is not None:
        return _fwd
    return _my_code_payload(db, current_user)


@router.post("/my-code/regenerate")
def regenerate_my_code(
    current_user: models.WebUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """换一个邀请码（邀请页标题旁的刷新钮）：作废当前码、生成新码。

    失效口径：旧码即刻停用——已分享出去的旧链接/旧码不能再绑定新的
    邀请关系；**已建立的邀请关系、已产生的返利与试用都不受影响**
    （关系行独立于码存在）。管理员发的渠道码不在此处理（本端点只
    轮换 my-code 当前展示的这张自助码）。
    """
    old = _active_code(db, current_user.id)
    if old is not None:
        old.is_active = False
        db.commit()
        logger.info("邀请码已轮换: user=%s old_code_id=%s", current_user.id, old.id)
    return _my_code_payload(db, current_user)


@router.get("/records")
def my_invitation_records(
    limit: int = 50,
    current_user: models.WebUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """我邀请的用户列表：脱敏名 + 注册时间 + 是否已付费 + 每人累计返利。

    返利口径（2026-11-14 起）：读钱包时代的计提台账
    （invite_rebate_accruals，元，pending+credited 合计）；旧积分返利
    台账已随货币下线全清，不再混进这个数字。
    """
    # Go biz 灰度·econ 分面（G8）：鉴权依赖已跑完，命中灰度 → Go 组装；
    # 未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_user, db, face="econ")
    if _fwd is not None:
        return _fwd
    from backend import invite_rebate
    from backend.agents import money

    records = db.query(models.InvitationRecord).filter(
        models.InvitationRecord.inviter_id == current_user.id
    ).order_by(models.InvitationRecord.created_at.desc()).limit(min(limit, 200)).all()

    invitee_ids = [r.invitee_id for r in records]
    rebate_totals = invite_rebate.totals_by_invitee(db, current_user.id, invitee_ids)
    paid_ids = {
        uid for (uid,) in db.query(models.SubscriptionOrder.user_id)
        .filter(models.SubscriptionOrder.user_id.in_(invitee_ids),
                models.SubscriptionOrder.status == "paid")
        .distinct().all()
    } if invitee_ids else set()
    names = {
        u.id: u.username for u in db.query(models.WebUser)
        .filter(models.WebUser.id.in_(invitee_ids)).all()
    } if invitee_ids else {}

    items = []
    for r in records:
        items.append({
            "id": r.id,
            "invitee_username": _mask_username(names.get(r.invitee_id)),
            "reward_points": r.reward_points,
            "paid": r.invitee_id in paid_ids,
            "rebate_total": float(money(rebate_totals.get(r.invitee_id, 0))),
            "created_at": r.created_at.isoformat() if r.created_at else None,
        })
    return {"total": len(items), "records": items}


@router.get("/rebates")
def my_rebates(
    limit: int = 50,
    current_user: models.WebUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """我的返利明细（计提台账逐笔）：谁付的费、付了多少、返多少、到账没。"""
    # Go biz 灰度·econ 分面（G8）：鉴权依赖已跑完，命中灰度 → Go 组装；
    # 未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_user, db, face="econ")
    if _fwd is not None:
        return _fwd
    from backend import invite_rebate

    rows = (
        db.query(models.InviteRebateAccrual)
        .filter(models.InviteRebateAccrual.inviter_id == current_user.id)
        .order_by(models.InviteRebateAccrual.id.desc())
        .limit(min(limit, 200))
        .all()
    )
    names = {
        u.id: u.username for u in db.query(models.WebUser)
        .filter(models.WebUser.id.in_({r.invitee_id for r in rows})).all()
    } if rows else {}
    totals = invite_rebate.totals_for_inviter(db, current_user.id)
    return {
        "total_rebate": float(totals["credited"] + totals["pending"]),
        "credited": f"{totals['credited']:.2f}",
        "pending": f"{totals['pending']:.2f}",
        "rebates": [
            invite_rebate.accrual_dto(r, _mask_username(names.get(r.invitee_id)))
            for r in rows
        ],
    }


# ==================== 福利试用码（2026-11-15 改版：生成码机制） ====================

#: 福利码分享链接的落地形态：与邀请链接同页（/login），trial 参数
#: 让注册页切到注册并在注册成功后走领取钩子（见 emby_portal.register）。
TRIAL_LINK_PATH = "/login?trial="


def _trial_code_payload(db: Session, row: models.InviteTrialCode,
                        creator: models.WebUser) -> dict:
    from backend import invite_trial

    dto = invite_trial.trial_code_dto(row, creator_name=creator.username)
    dto["link_path"] = f"{TRIAL_LINK_PATH}{row.code}"
    return dto


@router.get("/trial-codes")
def my_trial_codes(
    limit: int = 50,
    current_user: models.WebUser = Depends(get_current_user),
    db: Session = Depends(get_db),
    request: Request = None,
):
    """我生成的福利试用码列表 + 最新福利资格（福利邀请页签数据源）。"""
    # Go biz 灰度·econ 分面（G8）：鉴权依赖已跑完，命中灰度 → Go 组装；
    # 未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_user, db, face="econ")
    if _fwd is not None:
        return _fwd
    from backend import invite_trial

    return {
        "codes": invite_trial.my_trial_codes(db, current_user.id, limit),
        "welfare": invite_trial.welfare_status(db, current_user),
    }


@router.post("/trial-codes")
def generate_trial_code(
    current_user: models.WebUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """生成一张福利试用码（生成即占当月次数）。

    子账号禁经济动作口径沿用：子账号不能生成码（403，与钱包同口径）。
    资格/次数不满足回 400 + 人话原因；成功回码面 DTO + 分享链接路径。
    """
    from backend import invite_trial, sub_accounts

    sub_accounts.forbid_sub_account(current_user)
    try:
        row = invite_trial.generate_trial_code(db, current_user)
    except invite_trial.TrialCodeError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.commit()
    db.refresh(row)
    return {
        "code": _trial_code_payload(db, row, current_user),
        "welfare": invite_trial.welfare_status(db, current_user),
    }


class TrialClaimRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=32)


@router.post("/trial-codes/claim")
def claim_trial_code(
    payload: TrialClaimRequest,
    current_user: models.WebUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """凭福利码领取试用订阅（已登录用户事后输码领取的入口；注册流程
    带 trial_code 时走同一服务函数，见 emby_portal.register）。"""
    from backend import invite_trial

    try:
        grant = invite_trial.claim_trial_code(db, payload.code, current_user)
    except invite_trial.TrialCodeError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.commit()
    return {"claimed": True, "days": grant.days, "grant_id": grant.id}

