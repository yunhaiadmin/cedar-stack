"""卡码体系：续期码 / 白名单码 / 诱饵码 / 指名码

（注册码已于 2026-11-15 整体下线：code_type=1 退出一切创建/发放/
购买/核销路径，只剩存量历史行留在表里供审计，类型名映射保留仅为
展示这些历史行。）

借鉴 twilight-kotomi 的 RegCode 模型：一份数据结构靠 ``code_type`` 区分用途，
``days`` 表示授予或叠加的会员天数，诱饵码（蜜罐）靠 ``HONEY-`` 码前缀识别
（**零数据库表结构改动**：registration_codes 表不加列，只看码字符串本身），
``target_username`` 为指名码。

本项目与参考实现的差异：会员口径以 ``UserSubscription(end_date)`` 为**单一事实来源**
（v2.5.1 起 is_vip / 付费墙 / 后台订阅总览都按它现算），因此卡码的「天数」最终落到订阅上：
无生效订阅则新建一条，有则在其到期时间上叠加。
"""
from __future__ import annotations

import logging
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend import models
from backend.usernames import find_users_by_username_ci

logger = logging.getLogger(__name__)

# 卡码类型（对齐参考项目 type 1/2/3）
CODE_TYPE_REGISTER = 1  # 注册码（已下线：仅存量历史行，类型常量保留供识别）
CODE_TYPE_RENEW = 2  # 续期码：在原有到期时间上叠加
CODE_TYPE_WHITELIST = 3  # 白名单码：置为长期有效
CODE_TYPE_NAMES = {
    CODE_TYPE_REGISTER: "注册码",
    CODE_TYPE_RENEW: "续期码",
    CODE_TYPE_WHITELIST: "白名单码",
}
CODE_TYPE_PREFIX = {CODE_TYPE_REGISTER: "REG", CODE_TYPE_RENEW: "REN", CODE_TYPE_WHITELIST: "VIP"}

# 诱饵码（蜜罐）标识：码字符串以 "HONEY-" 开头即为诱饵码。
# 设计原则：零 DB 改动——registration_codes 表不加列，识别只看码本身
# （见 is_honeypot）；创建时由 render_code(decoy=True) 生成 HONEY- 前缀。
HONEY_PREFIX = "HONEY"
HONEY_MARK = "HONEY-"


def is_honeypot(raw) -> bool:
    """是否为诱饵码（蜜罐）

    接受 RegistrationCode 对象或原始码字符串：以 ``HONEY-``（大小写不敏感）
    开头的都是诱饵码。使用它的人会被自动封禁，兑换入口统一返回「卡码无效」，
    绝不暴露它是陷阱。
    """
    code = getattr(raw, "code", raw)
    return bool(code) and str(code).strip().upper().startswith(HONEY_MARK)


def discount_pct_text(pct) -> str:
    """实付百分比 → 中文折扣文案：85 → "8.5折"，90 → "9折"。

    discount_pct 在全站是「实付百分比」口径（85=八五折，实付 85%），不是「折扣百分比」。
    以前各处写 f"{pct}折"（→「85折」）或 f"{100 - pct}折"（→「15折」）都是错的，
    用户可见折扣文案统一走本函数（横切能力只许一套）。
    钳制到 1..99，与 economy._exchange_discount_amount 的 max(1, min(99, ...)) 同口径。
    """
    pct = max(1, min(99, int(pct or 0)))
    return f"{pct / 10:g}折"

PERMANENT_DAYS = 36500  # 永久近似（100 年）
DEFAULT_DAYS = 30
MAX_RANDOM_LEN = 40

# 易抄写字符集（去掉 0/1/I/O 等易混淆字符），与参考项目 base32-* 一致
_SAFE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_HEX_ALPHABET = "0123456789ABCDEF"
_URLSAFE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"

RANDOM_ALGORITHMS = {
    "base32-16": (_SAFE_ALPHABET, 16),
    "base32-20": (_SAFE_ALPHABET, 20),
    "base32-24": (_SAFE_ALPHABET, 24),
    "base32-32": (_SAFE_ALPHABET, 32),
    "hex20": (_HEX_ALPHABET, 20),
    "hex32": (_HEX_ALPHABET, 32),
    "digits-12": ("0123456789", 12),
    "digits-16": ("0123456789", 16),
    "urlsafe-24": (_URLSAFE_ALPHABET, 24),
    "urlsafe-32": (_URLSAFE_ALPHABET, 32),
}
DEFAULT_ALGORITHM = "base32-20"
DEFAULT_FORMAT = "{type}-{random}"


def normalize_days(days: Optional[int]) -> int:
    """天数规范化：0（未填）按 30 天；负数统一为 -1（永久）"""
    if days is None:
        return DEFAULT_DAYS
    days = int(days)
    if days == 0:
        return DEFAULT_DAYS
    return -1 if days < 0 else days


def format_days(days: Optional[int]) -> str:
    """给前端展示的天数文案"""
    days = normalize_days(days)
    return "永久" if days < 0 else f"{days} 天"


def random_part(algorithm: str = DEFAULT_ALGORITHM) -> str:
    alphabet, length = RANDOM_ALGORITHMS.get(algorithm, RANDOM_ALGORITHMS[DEFAULT_ALGORITHM])
    return "".join(secrets.choice(alphabet) for _ in range(length))


def render_code(
    *,
    code_type: int,
    days: int,
    index: int = 1,
    template: str = DEFAULT_FORMAT,
    algorithm: str = DEFAULT_ALGORITHM,
    decoy: bool = False,
) -> str:
    """按模板生成卡码

    支持占位符 ``{random}`` / ``{type}`` / ``{days}`` / ``{index}``；
    模板不含 ``{random}`` 时自动追加 ``-{random}``，避免批量生成出重复码。

    ``decoy=True`` 时生成 ``HONEY-<random>``（诱饵码）：用前缀标识身份，
    不占数据库列——这就是蜜罐的「零表结构改动」方案。
    """
    template = (template or DEFAULT_FORMAT).strip() or DEFAULT_FORMAT
    code = (
        template.replace("{type}", CODE_TYPE_PREFIX.get(code_type, "REG"))
        .replace("{days}", "PERM" if days < 0 else str(days))
        .replace("{index}", str(index))
    )
    if decoy:
        # 诱饵码强制 HONEY- 前缀：不走模板，避免自定义模板把标识吞掉
        code = f"{HONEY_MARK}{random_part(algorithm)}"
    elif "{random}" in template:
        code = code.replace("{random}", random_part(algorithm))
    else:
        code = f"{code}-{random_part(algorithm)}"
    return code[:64].upper()


def new_batch_id() -> str:
    """一次批量生成动作的批次标识：整批共用一个，核销时一人一批只许一张。

    生成入口（管理端生成 / 代理进货 / 用户礼品卡）在建码循环前取一个，
    写进这批每张码的 ``batch_id``。单个生成的码自成一批，限制不触发。
    """
    return uuid.uuid4().hex


# ==================== 会员天数授予 ====================


def code_realm_id(db: Session, code: Optional[models.RegistrationCode] = None) -> int:
    """这张卡码开通/续期的是**哪个服**的会员

    卡码是一个服一个的：乙服的卡码只能开通乙服的会员，不能在甲服播放。
    老数据（升级前生成、``realm_id`` 未标注）落到当前服——与全站 ``claim()``
    的口径一致，单服部署下就是那个唯一的服，行为与以前完全相同。
    """
    from backend import realms

    if code is not None and getattr(code, "realm_id", None):
        return int(code.realm_id)
    return realms.claim(db, None)


def realm_label(db: Session, realm_id: Optional[int]) -> str:
    """服名（给提示文案用；查不到时给个能指认的写法）"""
    from backend import realms

    realm = realms.realm_snapshot(db, realm_id)
    return realm.name if realm else f"#{realm_id}"


def _resolve_plan(db: Session, realm_id: Optional[int] = None):
    """卡码授予天数所用套餐

    优先配置 ``code_default_plan_id``（只在该套餐确实属于这个服时采用，
    否则乙服的卡码会拿甲服的套餐开会员），其次**这个服**启用中的套餐，
    最后回落到该服隐藏的「卡码开通」套餐（is_active=False，不在商店出现）。
    """
    from backend import realms

    target = realms.claim(db, realm_id)
    config = db.query(models.SystemConfig).filter(
        models.SystemConfig.key == "code_default_plan_id"
    ).first()
    if config and str(config.value or "").strip().isdigit():
        plan = db.query(models.SubscriptionPlan).filter(
            models.SubscriptionPlan.id == int(str(config.value).strip())
        ).first()
        if plan and (plan.realm_id is None or int(plan.realm_id) == target):
            return plan

    plan = (
        realms.scope(db.query(models.SubscriptionPlan), models.SubscriptionPlan.realm_id, target)
        .filter(models.SubscriptionPlan.is_active == True)  # noqa: E712
        .order_by(models.SubscriptionPlan.sort_order)
        .first()
    )
    if plan:
        return plan

    plan = db.query(models.SubscriptionPlan).filter(
        models.SubscriptionPlan.name == "卡码开通",
        models.SubscriptionPlan.realm_id == target,
    ).first()
    if not plan:
        plan = models.SubscriptionPlan(
            name="卡码开通", description="卡码开通/续期自动创建（不在商店展示）",
            price=0, duration_days=DEFAULT_DAYS, is_active=False, sort_order=999,
            realm_id=target,
        )
        db.add(plan)
        # 不提交：这一段的调用方（卡码核销 / 注册）稍后与「发天数 + 记消耗」一起提交，
        # 建计划与开会员必须同一个事务，否则会出现「计划建好了、会员没开成」的中间态
        db.flush()
    return plan


def _resolve_specified_plan(db: Session, plan_id: int, target: int):
    """调用方指定的套餐（福利试用专属套餐等）：可用才返回，否则 None

    只认「套餐存在且归属与目标服一致（未标注服的套餐视为全服通用）」，
    与 ``_resolve_plan`` 对 ``code_default_plan_id`` 的归属校验同口径；
    不要求 ``is_active``——指定场景用的正是隐藏套餐（如试用专属套餐
    不在商店展示）。不存在 / 跨服都记 warning 并回退现行解析，绝不把
    别的服的套餐开到本服，也绝不让发放因此失败。
    """
    plan = db.query(models.SubscriptionPlan).filter(
        models.SubscriptionPlan.id == int(plan_id)
    ).first()
    if plan is None:
        logger.warning("指定套餐不存在，回退默认套餐解析: plan_id=%s", plan_id)
        return None
    if plan.realm_id is not None and int(plan.realm_id) != int(target):
        logger.warning(
            "指定套餐不属于目标服，回退默认套餐解析: plan_id=%s plan_realm=%s target_realm=%s",
            plan_id, plan.realm_id, target)
        return None
    return plan


def grant_membership_days(db: Session, user: models.WebUser, days: int,
                          realm_id: Optional[int] = None,
                          plan_id: Optional[int] = None) -> models.UserSubscription:
    """按天数开通或延长**某个服**的会员，返回生效中的订阅

    会员是一个服一个：续期只在**同一个服**里叠加（乙服的续期码不该延长甲服的会员），
    新建时把归属服写进 ``UserSubscription.realm_id``——付费墙是按服严格匹配的，
    写空的话这张卡码开的会员在 EA 上根本放不了。

    ``realm_id`` 为空时归当前服（``realms.claim``）：单服部署下就是原来那个唯一的服。

    ``plan_id`` 为空时套餐走 ``_resolve_plan`` 现行口径（一字不变）；
    指定时只影响**新建**订阅建在哪个套餐上（已有生效订阅仍是叠加天数、
    套餐不变），且指定套餐不存在 / 不属于目标服时回退现行口径并发放
    照常（见 ``_resolve_specified_plan``）。

    并发（L-010）：入口先拿 ``economy.subscription_grant_lock`` 按（用户，服）
    串行再做「查-改/查-增」——``with_for_update()`` 只在行存在时有效，无行可锁时
    两并发事务会各自新建（双 active 行、第二张码的天数并行消耗）；SQLite 忽略
    该子句、改走进程内 RLock 兜底。

    **不提交**：调用方必须把「记卡码消耗」和「发天数」放在同一个事务里提交。
    旧实现在这里就 commit（``consume`` 里再 commit 一次），于是注册流程里两次提交之间
    崩一次就成了「码已经烧掉、会员没到账」，反过来顺序则可能是「会员到账、码还能再用」
    ——两阶段提交不一致（见 docs/performance.md）。
    """
    from backend import realms
    from backend.api.economy import _grant_realm_for_key, subscription_grant_lock

    total = PERMANENT_DAYS if days < 0 else max(int(days), 1)
    now = datetime.now()
    # 并发说明（L-010，与 economy._grant_subscription 的 r52 缺口同款）：
    # with_for_update() 只在行存在时有效，无行可锁时两并发事务各自 INSERT，
    # 产生双 active 行。入口先拿 subscription_grant_lock 按（用户，服）串行，
    # 再做「查-改/查-增」；PG 下事务级 advisory lock 覆盖到调用方提交之后，
    # 第二个事务的检查一定能看到第一个已提交的行；SQLite 用进程内 RLock 兜底。
    # 锁 key 与目标服都在锁外算好：key 用只读快照（不触发建服+commit，与
    # _grant_subscription 同一取法）；claim 在锁外算，避免空库建服时 commit
    # 提前释放 advisory lock。锁序：先拿本锁、再拿任何行锁（与 economy 同款
    # 纪律）。本函数是卡码核销 / invite_trial / promotion 三处发天的共用口，
    # 锁下沉于此即全覆盖。
    key_realm = _grant_realm_for_key(db, realm_id)
    target = realms.claim(db, realm_id)
    with subscription_grant_lock(db, user.id, key_realm):
        sub = (
            db.query(models.UserSubscription)
            .filter(
                models.UserSubscription.user_id == user.id,
                models.UserSubscription.realm_id == target,
                models.UserSubscription.status == "active",
                models.UserSubscription.end_date > now,
            )
            .order_by(models.UserSubscription.end_date.desc())
            .with_for_update()
            .first()
        )
        if sub:
            # 同服已有生效订阅：叠加（续期语义），而非覆盖
            sub.end_date = sub.end_date + timedelta(days=total)
            sub.status = "active"
        else:
            plan = _resolve_specified_plan(db, plan_id, target) if plan_id else None
            if plan is None:
                plan = _resolve_plan(db, target)
            sub = models.UserSubscription(
                user_id=user.id, plan_id=plan.id, start_date=now,
                end_date=now + timedelta(days=total), status="active",
                realm_id=target,
            )
            db.add(sub)
        db.flush()   # 拿主键；提交由调用方负责（与 economy._grant_subscription 同一口径）
    # 订阅分档权益（PR-1）：本函数是卡码核销/邀请奖励发天的发放口（不走
    # _grant_subscription），同样要清该用户的权益解析缓存（见
    # backend/entitlements.py；跨进程靠 60 秒 TTL 兜底）。
    from backend import entitlements as _entitlements

    _entitlements.invalidate(user_id=user.id)
    return sub


# ==================== 卡码识别与核销 ====================


def find_reg_code(db: Session, raw: str) -> Optional[models.RegistrationCode]:
    if not raw:
        return None
    return (
        db.query(models.RegistrationCode)
        .filter(func.upper(models.RegistrationCode.code) == raw.strip().upper())
        .first()
    )


REDEMPTION_KIND_REG = "reg"


def user_already_redeemed(db: Session, kind: str, code, user_id: int) -> bool:
    """这个用户是否已经用过这张码（H5）：核销记录表 + 升级前留在 ``used_by`` 里的审计"""
    if user_id is None:
        return False
    hit = db.query(models.CodeRedemption.id).filter(
        models.CodeRedemption.code_kind == kind,
        models.CodeRedemption.code_id == code.id,
        models.CodeRedemption.user_id == user_id,
    ).first()
    if hit is not None:
        return True
    used = {i.strip() for i in str(getattr(code, "used_by", "") or "").split(",") if i.strip()}
    return str(user_id) in used


def record_redemption(db: Session, kind: str, code_id: int, user_id: int) -> bool:
    """在当前事务里登记「这个人用过这张码」；唯一约束冲突（已用过 / 并发重复提交）返回 False

    冲突时会 ``rollback`` 整个事务（SQLite 的 SAVEPOINT 不可靠，不做嵌套事务）；
    调用方拿到 False 必须直接拒绝，不要再继续写。
    """
    from sqlalchemy.exc import IntegrityError

    db.add(models.CodeRedemption(code_kind=kind, code_id=code_id, user_id=user_id))
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return False
    return True


def user_already_redeemed_batch(db: Session, code: models.RegistrationCode,
                                user_id: int) -> bool:
    """这个用户是否已经领过**这一批**的任一张码（一人一批一码，2026-11-23）

    存量码 ``batch_id`` 为空 = 各自成批，恒 False、不追溯。判定双查：
    核销流水（按 batch 反查同批码的核销记录）＋批次占位表——两者都在
    核销的同一事务里写入，正常不会分开，占位表是纵深兜底。

    只认「同批的**另一张**码」：本张码自己的记录由每码一次的判定负责，
    也避免 claim 失败复查时把本事务未提交的登记行误判成已领过同批。
    """
    batch_id = getattr(code, "batch_id", None)
    if not batch_id or user_id is None:
        return False
    hit = (
        db.query(models.CodeRedemption.id)
        .join(models.RegistrationCode,
              models.RegistrationCode.id == models.CodeRedemption.code_id)
        .filter(
            models.CodeRedemption.code_kind == REDEMPTION_KIND_REG,
            models.CodeRedemption.user_id == user_id,
            models.CodeRedemption.code_id != code.id,
            models.RegistrationCode.batch_id == batch_id,
        )
        .first()
    )
    if hit is not None:
        return True
    claim = db.query(models.CodeBatchClaim.id).filter(
        models.CodeBatchClaim.batch_id == batch_id,
        models.CodeBatchClaim.user_id == user_id,
        models.CodeBatchClaim.code_id != code.id,
    ).first()
    return claim is not None


def claim_batch(db: Session, code: models.RegistrationCode, user_id: int) -> bool:
    """在当前事务里占位「这个人领过这一批」；唯一约束冲突返回 False

    与 ``record_redemption`` 同一写法：同批两张不同的码被同一用户同时
    提交时，预检查会双双通过，只有 ``code_batch_claims`` 的
    ``(batch_id, user_id)`` 唯一约束能在数据库层挡住第二个。冲突时
    ``rollback`` 整个事务，调用方拿到 False 必须直接拒绝。
    无批次（存量码）直接 True，不占位。
    """
    batch_id = getattr(code, "batch_id", None)
    if not batch_id:
        return True
    db.add(models.CodeBatchClaim(batch_id=batch_id, user_id=user_id,
                                 code_id=code.id))
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        return False
    return True


def batch_per_user_limit(code: models.RegistrationCode) -> Optional[int]:
    """本批的用户级限领设置（per_user_limit）：NULL/0/负数 = 未设置。

    与一人一批一码硬规则的关系（2026-11-29 参数补全的用户批准口径）：
    硬规则是「同批一人只许一张」，由 CodeBatchClaim 的 (batch_id, user_id)
    唯一约束在数据库层兜底，对所有带 batch_id 的码无条件生效。本参数
    **不得削弱**它——即使管理员把 per_user_limit 填成 5，用户在同一批里
    领第二张仍会被批次占位挡下。因此本参数只作两件事：把「本批上限」
    显式声明出来（生成/列表可见），以及在核销预检里做一次计数纵深校验
    （见 user_batch_redeem_count 与 _redeem_found_code）；有效上限恒为 1。
    """
    value = getattr(code, "per_user_limit", None)
    return int(value) if value and int(value) > 0 else None


def user_batch_redeem_count(db: Session, code: models.RegistrationCode,
                            user_id: int) -> int:
    """这个用户已核销本批的张数（核销流水口径）。

    无批次（存量码）恒 0。本张码自己的流水由「每人每码一次」负责，
    这里数的是同批全部码（含本张，调用点在本张未核销时计数即为他张数）。
    """
    batch_id = getattr(code, "batch_id", None)
    if not batch_id or user_id is None:
        return 0
    return (
        db.query(func.count(models.CodeRedemption.id))
        .join(models.RegistrationCode,
              models.RegistrationCode.id == models.CodeRedemption.code_id)
        .filter(
            models.CodeRedemption.code_kind == REDEMPTION_KIND_REG,
            models.CodeRedemption.user_id == user_id,
            models.RegistrationCode.batch_id == batch_id,
        )
        .scalar()
    ) or 0


def claim_code(db: Session, code: models.RegistrationCode, user_id: int) -> bool:
    """**原子占位**一次卡码消耗：抢不到（已停用 / 过期 / 用尽）返回 False

    「先读 use_count 判断、再写 use_count + 1」是读-改-写：同一张 ``max_uses=1`` 的卡码
    被两个请求同时提交时，两边都读到 ``use_count=0``，于是各发一份会员天数（重复核销）。
    这里改成条件 ``UPDATE``：只有「仍然可用」的那一行会被 +1，并发下的第二个请求拿到
    ``rowcount=0``，直接拒绝。

    条件里把「是否可用」表达完整，所以它同时也是可用性判定：
    停用 / 过期 / 用尽的卡码都进不了 WHERE。**不提交**——消耗与发奖必须同一个事务
    （见 ``grant_membership_days``），调用方提交前崩溃时两者一起回滚，
    不会留下「码烧了、会员没到账」或「会员到账、码还能再用」。
    """
    # H5：同一个人同一张码最多一次——先在本事务里登记（唯一约束），冲突即拒绝
    if user_already_redeemed(db, REDEMPTION_KIND_REG, code, user_id):
        return False
    # 一人一批一码（2026-11-23）：同批只许一张——先查再占位，唯一约束兜底并发。
    # 占位排在每码登记之前：它冲突时 rollback 不会误伤已登记的核销记录。
    if user_already_redeemed_batch(db, code, user_id):
        return False
    if not claim_batch(db, code, user_id):
        return False
    if not record_redemption(db, REDEMPTION_KIND_REG, code.id, user_id):
        return False
    now = datetime.now()
    claimed = (
        db.query(models.RegistrationCode)
        .filter(
            models.RegistrationCode.id == code.id,
            models.RegistrationCode.is_active.is_(True),
            or_(models.RegistrationCode.expires_at.is_(None),
                models.RegistrationCode.expires_at > now),
            or_(models.RegistrationCode.max_uses.is_(None),
                models.RegistrationCode.use_count < models.RegistrationCode.max_uses),
        )
        .update({models.RegistrationCode.use_count:
                 func.coalesce(models.RegistrationCode.use_count, 0) + 1},
                synchronize_session=False)
    )
    if not claimed:
        return False
    # 同一事务里补上审计字段与「用满自动停用」；读的是本事务刚 +1 后的值
    code.use_count = (code.use_count or 0) + 1
    used = [i for i in str(code.used_by or "").split(",") if i.strip()]
    used.append(str(user_id))
    code.used_by = ",".join(dict.fromkeys(used))[:500]
    if code.max_uses and code.use_count >= code.max_uses:
        code.is_active = False
    return True


def grant_days_for(code: models.RegistrationCode) -> int:
    """该卡码应授予的天数：白名单码一律长期有效，其余取 days"""
    if code.code_type == CODE_TYPE_WHITELIST:
        return -1
    return normalize_days(code.days)


# 余额码（reward_type=balance，钱包批 1，2026-11-14）：核销即钱包入账，
# 面额在 balance_value（元），发放走 backend/wallet.py 的账本服务。
REWARD_BALANCE = "balance"


# 核销失败机器码（error_code）：随失败结果一起返回，供端点/前端区分
# 「码本身明确无效」与限流、系统错误。用户侧文案仍走 message/detail 人话。
CODE_ERROR_USED_UP = "CODE_USED_UP"        # 已被用尽 / 并发抢占失败（已被别人使用）
CODE_ERROR_DISABLED = "CODE_DISABLED"      # 已停用
CODE_ERROR_EXPIRED = "CODE_EXPIRED"          # 已过期
CODE_ERROR_NOT_FOUND = "CODE_NOT_FOUND"      # 不存在
CODE_ERROR_SELF_USED = "CODE_SELF_USED"      # 自己已使用过（每个账号每张码限用一次）
CODE_ERROR_BATCH_LIMIT = "CODE_BATCH_LIMIT"  # 自己已领过同批的码（每个账号每批限领一张）
CODE_ERROR_NOT_STARTED = "CODE_NOT_STARTED"  # 尚未到生效起始时间（starts_at，参数补全 2026-11-29）
CODE_ERROR_USER_LIMIT = "CODE_USER_LIMIT"  # 达到本批的用户级限领上限（per_user_limit，参数补全 2026-11-29）
CODE_ERROR_NAMED_OTHER = "CODE_NAMED_OTHER"  # 指名码，限指定账号使用
CODE_ERROR_REGISTER_ONLY = "CODE_REGISTER_ONLY"  # 存量注册码（已停用）走兑换入口

# 注册码已于 2026-11-15 整体下线：code_type=1 不再有任何可用入口，
# 存量码在兑换入口一律明确拒绝（不消耗），文案如实说明已停止使用。
REGISTER_CODE_ONLY_MESSAGE = "注册码已停止使用"

# 「明确无效」集合：命中这些状态的尝试，再试多少次答案都一样，与限流无关。
# 端点层对这类结果直接返回业务文案，不许用 429 把真原因盖掉（见 api/user.py）。
CLEARLY_INVALID_CODE_ERRORS = frozenset({
    CODE_ERROR_USED_UP, CODE_ERROR_DISABLED, CODE_ERROR_EXPIRED,
    CODE_ERROR_NOT_FOUND, CODE_ERROR_SELF_USED, CODE_ERROR_NAMED_OTHER,
    CODE_ERROR_BATCH_LIMIT, CODE_ERROR_NOT_STARTED, CODE_ERROR_USER_LIMIT,
})

# 已用尽 / 已被使用的统一用户文案。旧文案有「卡码已用尽」（预检/reg_code_error）
# 与「卡码已被使用」（并发抢占失败）两种说法，用户分不清是不是一回事，统一到这句。
# （2026-11-15：原文案误称「注册码」，本句是全卡码通用文案，改回「卡码」。）
CODE_USED_UP_MESSAGE = "该卡码已被使用"

# 一人一批一码的用户文案（2026-11-23）：与「每张码限用一次」分开说，
# 用户要能分清是「这张用过了」还是「这批领过了」。
CODE_BATCH_LIMIT_MESSAGE = "这批卡码每人只能领一个，你已经领过了"

# 用户级限领（per_user_limit）的用户文案：与批次硬规则分开说，
# 这是「这批给你设了上限、你已领满」的口径。
CODE_USER_LIMIT_MESSAGE = "你已达到这批卡码的领取上限"


def not_started_message(code: models.RegistrationCode) -> str:
    """未到生效起始时间的人话文案：把生效时刻说清，用户不用猜。"""
    starts = getattr(code, "starts_at", None)
    if starts:
        return f"这批卡码将于 {starts.strftime('%Y-%m-%d %H:%M')} 起生效，请到时再来"
    return "这批卡码尚未生效，请稍后再来"


def reg_code_error(code: models.RegistrationCode) -> Optional[str]:
    """卡码自身可用性检查（不论使用者）"""
    if not code.is_active:
        return "卡码已停用"
    if getattr(code, "starts_at", None) and code.starts_at > datetime.now():
        return not_started_message(code)
    if code.expires_at and code.expires_at < datetime.now():
        return "卡码已过期"
    if code.max_uses and code.use_count >= code.max_uses:
        return CODE_USED_UP_MESSAGE
    return None


def reg_code_error_code(code: models.RegistrationCode) -> Optional[str]:
    """reg_code_error 的机器码版本（判定顺序必须与 reg_code_error 一致：停用→未生效→过期→用尽）"""
    if not code.is_active:
        return CODE_ERROR_DISABLED
    if getattr(code, "starts_at", None) and code.starts_at > datetime.now():
        return CODE_ERROR_NOT_STARTED
    if code.expires_at and code.expires_at < datetime.now():
        return CODE_ERROR_EXPIRED
    if code.max_uses and code.use_count >= code.max_uses:
        return CODE_ERROR_USED_UP
    return None


def preview_code(db: Session, raw: str, username: Optional[str] = None) -> dict:
    """统一识别卡码 / 邀请码 / 兑换码 / 优惠券，供前端唯一那个核销入口预览

    对齐参考项目的 previewCode：一个入口自动识别来源，前端无需分类调用。

    v2.10.1：优惠券也并进这一个入口。此前它是钱包页上另起的一条输入框，
    与「卡码 · 兑换码」并排成两个「输入码 → 应用」的面板——同一页两个兑换入口，
    用户要先猜自己手里那张码该填哪边。现在由服务端判定来源，前端只渲染结果。
    """
    raw = (raw or "").strip()
    if not raw:
        return {"valid": False, "kind": "unknown", "message": "请输入卡码"}

    code = find_reg_code(db, raw)
    if code:
        error = reg_code_error(code)
        named_ok = True
        named_ambiguous = False
        if code.target_username:
            # 指名 target 若大小写不敏感命中多个账号，这张码对谁都不许放行。
            named_ambiguous = len(find_users_by_username_ci(db, code.target_username)) > 1
            named_ok = (not named_ambiguous and bool(username)
                        and code.target_username.strip().lower() == username.strip().lower())
        realm_id = code_realm_id(db, code)
        reward_type = getattr(code, 'reward_type', 'subscription') or 'subscription'
        preview = {
            "valid": error is None and named_ok,
            "kind": "code",
            "code_type": code.code_type,
            "type_name": CODE_TYPE_NAMES.get(code.code_type, "卡码"),
            "reward_type": reward_type,
            "days": normalize_days(code.days),
            "days_text": format_days(code.days),
            "is_named": bool(code.target_username),
            "target_username": code.target_username,
            "remaining_uses": max((code.max_uses or 0) - (code.use_count or 0), 0),
            # 卡码是一个服一个的：用户有权在核销前就知道这开的是哪个服的会员
            "realm_id": realm_id,
            "realm_name": realm_label(db, realm_id),
            "message": error or ("该卡码的指名账号不唯一，请联系管理员处理" if named_ambiguous
                                 else "该卡码限指定账号使用" if not named_ok else "卡码有效"),
        }
        # M1：非订阅奖励类型在预览中说明
        if reward_type == 'discount':
            preview["discount_pct"] = getattr(code, 'discount_pct', 0) or 0
            preview["message"] = error or (f"折扣卡码（{discount_pct_text(preview['discount_pct'])}）" if named_ok else "该卡码限指定账号使用")
        elif reward_type == REWARD_BALANCE:
            from decimal import Decimal

            value = getattr(code, 'balance_value', None) or Decimal("0")
            preview["balance_value"] = f"{value:.2f}"
            preview["message"] = error or (f"余额卡码（到账 ${value:.2f}）" if named_ok else "该卡码限指定账号使用")
        if named_ambiguous and not error:
            # 上面各奖励分支按 named_ok 选文案，会把歧义文案覆盖回「限指定账号」，这里统一盖回。
            preview["message"] = "该卡码的指名账号不唯一，请联系管理员处理"
        if code.code_type == CODE_TYPE_REGISTER and error is None and named_ok:
            # 注册码已下线（2026-11-15）：存量码没有任何可用入口，
            # 预览就如实说明已停止使用，不让用户以为还能在哪用掉它。
            preview["valid"] = False
            preview["message"] = "这是注册码，已停止使用"
        # 明确无效时附机器码：端点层据此把业务文案优先于限流 429 返回
        _ec = reg_code_error_code(code) or (CODE_ERROR_NAMED_OTHER if not named_ok else None)
        if _ec:
            preview["error_code"] = _ec
        return preview

    invitation = db.query(models.InvitationCode).filter(
        func.upper(models.InvitationCode.code) == raw.upper()
    ).first()
    if invitation:
        return {
            "valid": False, "kind": "invite", "days": 0, "days_text": "-",
            "message": "这是邀请码，请在注册页填写",
        }

    # 优惠券（v2.10.0）：付费时抵扣，与卡码/兑换码同一个入口识别，
    # 真正的额度与门槛校验在试算时由 coupons.quote 按商品给出
    coupon = db.query(models.CouponCode).filter(
        func.upper(models.CouponCode.code) == raw.upper()
    ).first()
    if coupon:
        return {
            "valid": bool(coupon.is_active),
            "kind": "coupon",
            "days": 0,
            "days_text": "-",
            "message": ("这是优惠券，点「使用」按当前商品试算折扣"
                        if coupon.is_active else "该优惠券已停用"),
        }

    return {"valid": False, "kind": "unknown", "message": "卡码不存在",
            "error_code": CODE_ERROR_NOT_FOUND}


def redeem_code(db: Session, user: models.WebUser, raw: str) -> dict:
    """核销卡码（已登录兑换入口）：续期码 / 白名单码

    - 奖励类型（reward_type）：subscription 会员天数 /
      discount 折扣权益 / balance 钱包余额入账（钱包批 1）；
      points 能量型已随货币下线，占位前直接拒绝、不烧码
    - 注册码（code_type=1）：已于 2026-11-15 整体下线——本入口
      明确拒绝并说明已停止使用，任何入口都不再核销它
    - 续期码：在当前到期时间上叠加天数
    - 白名单码：置为长期有效
    - 诱饵码：不暴露身份，统一返回「卡码无效」，同时封禁账号并落安全日志
    - 指名码：非空 target_username 仅限该用户使用
    """
    from backend.authlog import record_event

    raw = (raw or "").strip()
    if not raw:
        return {"success": False, "message": "请输入卡码"}

    code = find_reg_code(db, raw)
    if not code:
        preview = preview_code(db, raw)
        result = {"success": False, "message": preview.get("message") or "卡码无效"}
        if preview.get("error_code"):
            result["error_code"] = preview["error_code"]
        return result

    if is_honeypot(code):
        # 蜜罐：诱饵码只应出现在盗版/破解渠道，使用即视为违规。
        # 顺序是关键：诱饵判定必须在可用性检查之前——陷阱不能因为
        # 「已用尽 / 已过期 / 已停用」就失效；也不走 claim_code（不占 use_count，
        # 陷阱永不烧尽）。管理员想收网时直接在后台停用/删除该码即可。
        user.is_active = False
        logger.warning(
            "诱饵码触发：用户 %s (id=%s) 于 %s 使用了诱饵码 %s，账号已自动封禁",
            user.username, user.id,
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"), code.code,
        )
        record_event(
            db, username=user.username, user_id=user.id, success=False,
            reason="decoy_code", detail=f"使用了诱饵码 {code.code}，账号已自动封禁",
        )
        db.commit()
        return {"success": False, "message": "卡码无效"}

    if code.code_type == CODE_TYPE_REGISTER:
        # 注册码已下线（2026-11-15）：存量注册码在兑换入口明确拒绝、
        # 不消耗。判定放在蜜罐之后——诱饵码不论类型都要先触发陷阱，
        # 不能被这条分流短路掉封禁与安全日志。
        return {"success": False, "message": REGISTER_CODE_ONLY_MESSAGE,
                "error_code": CODE_ERROR_REGISTER_ONLY}

    return _redeem_found_code(db, user, code)




def _redeem_found_code(db: Session, user: models.WebUser,
                       code: models.RegistrationCode) -> dict:
    """已定位卡码的核销主体：可用性 / 指名 / 原子占位 / 代理归属 / 按奖励发奖。

    只服务 redeem_code（已登录兑换）一个入口：占位 CAS、代理落账与
    四种奖励的分派口径只许一套。本函数不提交，提交由入口调用方负责。
    """
    error = reg_code_error(code)
    if error:
        return {"success": False, "message": error,
                "error_code": reg_code_error_code(code)}

    if code.target_username and len(find_users_by_username_ci(db, code.target_username)) > 1:
        # 指名账号大小写不敏感命中多个异壳账号：给谁都可能是错的，明确拒绝，
        # 不许因为当前用户恰好是其中之一就放行（旧行为等于异壳号都能用）。
        return {"success": False, "message": "该卡码的指名账号不唯一，请联系管理员处理",
                "error_code": CODE_ERROR_NAMED_OTHER}

    if code.target_username and code.target_username.strip().lower() != (user.username or "").lower():
        return {"success": False, "message": "该卡码限指定账号使用",
                "error_code": CODE_ERROR_NAMED_OTHER}

    # M1 统一码系统：根据 reward_type 发放不同奖励（提前算好，
    # 下面的会员门与后面的发奖分派共用同一个判定，不许各算各的）
    reward_type = getattr(code, 'reward_type', 'subscription') or 'subscription'

    if reward_type == 'points':
        # 能量已随货币下线（2026-11-13）：能量卡码不再核销，占位前直接拒绝、不烧码。
        return {"success": False, "message": "能量卡码已下线，无法核销，请联系管理员"}

    if reward_type == REWARD_BALANCE:
        # 余额码面额预检：坏码（无面额）在占位前拒绝、不烧码；面额在
        # 生成阶段已校验 >0，这里是纵深防御（存量坏数据/手工改库）。
        from decimal import Decimal

        if (getattr(code, 'balance_value', None) or Decimal("0")) <= 0:
            return {"success": False, "message": "该余额卡码面额无效，请联系管理员"}

    days = grant_days_for(code)
    # 这张卡码属于哪个服，就判定/开通哪个服的会员（甲服的会员不算乙服的）
    target = code_realm_id(db, code)
    target_name = realm_label(db, target)

    # 先原子占位再发奖：并发提交同一张卡码时只有一个请求能拿到那一行（见 claim_code）。
    # 抢不到 = 这张码在这次请求之前已经被用掉，如实告诉用户，不发天数。
    if user_already_redeemed(db, REDEMPTION_KIND_REG, code, user.id):
        return {"success": False, "message": "你已经使用过这张卡码（每个账号每张码限用一次）",
                "error_code": CODE_ERROR_SELF_USED}
    if user_already_redeemed_batch(db, code, user.id):
        return {"success": False, "message": CODE_BATCH_LIMIT_MESSAGE,
                "error_code": CODE_ERROR_BATCH_LIMIT}
    # 用户级限领（per_user_limit，2026-11-29 参数补全）：批次显式设了上限时
    # 做一次计数纵深校验。它排在批次硬规则预检之后——硬规则（每批 1 张）
    # 先行，本检查只在占位记录缺失等纵深场景兜底，永不放宽硬规则。
    _user_limit = batch_per_user_limit(code)
    if _user_limit is not None and code.batch_id:
        if user_batch_redeem_count(db, code, user.id) >= _user_limit:
            return {"success": False, "message": CODE_USER_LIMIT_MESSAGE,
                    "error_code": CODE_ERROR_USER_LIMIT}
    if not claim_code(db, code, user.id):
        # 并发下输给同批另一张码时，claim 只报「用尽」口径——复查一次批次
        # 状态，给用户准确原因（对方事务尚未提交时查不到，退回用尽文案）。
        if user_already_redeemed_batch(db, code, user.id):
            return {"success": False, "message": CODE_BATCH_LIMIT_MESSAGE,
                    "error_code": CODE_ERROR_BATCH_LIMIT}
        return {"success": False, "message": CODE_USED_UP_MESSAGE,
                "error_code": CODE_ERROR_USED_UP}

    # 代理分销：代理出码（agent_id 非空）核销成功 → 销售归属落账。
    # 与占位同一事务：后续发奖失败回滚时归属一并撤销，
    # 不会出现「卖出去了没记账」或「没卖出去记了账」。
    if getattr(code, "agent_id", None):
        from backend import agents as agent_service

        agent_service.record_sale(db, code, user.id)

    # 占位与发奖在同一个事务里（本函数不提交，由调用方提交）；
    # 中间崩溃会一起回滚，不会出现「码烧了、会员没到账」
    if code.code_type == CODE_TYPE_WHITELIST:
        # 白名单码（2026-11-01 修复）：语义是「账号置为长期有效」，与
        # reward_type 无关。此前按 reward_type 分派只永久化其中一处、
        # 其余型白名单语义全丢——用户实测没生效。现行口径只落一处：
        # 该服订阅长期（days=-1 → PERMANENT_DAYS）。（公益资格与查看
        # 凭证两处均已下线，白名单语义不再含资格与凭证。）
        grant_membership_days(db, user, days, target)
        db.flush()
        # 创世编号：成为白名单即按先后落号（存量未落号的一并按痕迹
        # 顺序补齐，见 ensure_whitelist_serials）。编号是展示向加分项，
        # 落号失败不许拖垮已到账的核销——异常只记日志，个人页读时再补。
        try:
            ensure_whitelist_serials(db)
        except Exception:
            logger.warning(
                "白名单创世编号落号失败 user_id=%s", user.id, exc_info=True)
        type_name = CODE_TYPE_NAMES.get(code.code_type, "卡码")
        return {
            "success": True,
            "message": f"{type_name}核销成功，账号已置为长期有效（会员长期有效）",
            "code_type": code.code_type,
            "reward_type": reward_type,
            "days": days,
            "realm_id": target,
            "realm_name": target_name,
        }
    if reward_type == 'discount':
        pct = getattr(code, 'discount_pct', 0) or 0
        if pct <= 0 or pct >= 100:
            return {"success": False, "message": "该码的折扣无效"}
        # 发放一张折扣权益（复用 ExchangeDiscountCredit 表）
        credit = models.ExchangeDiscountCredit(
            user_id=user.id,
            exchange_code_id=0,  # 统一码系统：来源为 registration_codes
            discount_pct=pct,
            status='unused',
            expires_at=code.expires_at,
        )
        # 记录来源码信息到备注（表结构无来源字段，用 user 备注区分）
        db.add(credit)
        type_name = CODE_TYPE_NAMES.get(code.code_type, "卡码")
        return {
            "success": True,
            "message": f"{type_name}核销成功，获得 {discount_pct_text(pct)} 优惠券一张",
            "code_type": code.code_type,
            "reward_type": "discount",
            "discount_pct": pct,
        }
    if reward_type == REWARD_BALANCE:
        # 余额码：占位已在上方完成（claim_code 原子占位 + 每人每码一次），
        # 这里只在同一事务里入账——提交由入口调用方统一负责，中间崩溃
        # 时占位与入账一起回滚，不会出现「码烧了、钱没到账」。
        from backend import wallet as wallet_service

        amount = wallet_service.money(getattr(code, 'balance_value', 0) or 0)
        entry, _replayed = wallet_service.credit(
            db, user.id, amount, kind="gift_code",
            ref_id=f"code:{code.id}",
            note="兑换码入账")
        type_name = CODE_TYPE_NAMES.get(code.code_type, "卡码")
        return {
            "success": True,
            "message": f"{type_name}核销成功，钱包到账 ${amount:.2f}",
            "code_type": code.code_type,
            "reward_type": "balance",
            "balance_value": f"{amount:.2f}",
            "balance_after": f"{entry.balance_after:.2f}",
            "realm_id": target,
            "realm_name": target_name,
        }
    # 默认：subscription，会员天数
    sub = grant_membership_days(db, user, days, target)

    type_name = CODE_TYPE_NAMES.get(code.code_type, "卡码")
    return {
        "success": True,
        "message": (f"{type_name}核销成功，「{target_name}」会员到期时间 "
                    f"{sub.end_date.strftime('%Y-%m-%d %H:%M')}"),
        "code_type": code.code_type,
        "reward_type": "subscription",
        "days": days,
        "realm_id": target,
        "realm_name": target_name,
        "end_date": sub.end_date.isoformat(),
    }


# ==================== 白名单账号名单 / 回收（2026-11-01） ====================

# 订阅 end_date 距今超过这个天数视为「长期」（PERMANENT_DAYS=36500 近似
# 口径的一半）：核销白名单码落的订阅是 +36500 天，正常续费/购买永远到不了
# 50 年量级，两者不会混淆。
LONGTERM_SUB_MIN_DAYS = 18250


def _whitelist_status(db: Session, user: models.WebUser, now: datetime) -> dict:
    """某账号当前「永久」状态（判定与全站各口径一致，只读组装）。

    历史上是三处（公益资格/查看行/订阅）；公益资格已随福利服役族于
    2026-11-14 删除、查看凭证已随公益服删除下线，白名单核销只落
    订阅长期一处，故 is_permanent_active 只看订阅长期。
    """
    sub_longterm = (
        db.query(models.UserSubscription.id)
        .filter(models.UserSubscription.user_id == user.id,
                models.UserSubscription.status == "active",
                models.UserSubscription.end_date
                > now + timedelta(days=LONGTERM_SUB_MIN_DAYS))
        .first() is not None
    )
    return {
        "subscription_longterm": sub_longterm,
        "is_permanent_active": sub_longterm,
    }


def _whitelist_traces(db: Session) -> dict:
    """白名单码核销痕迹：user_id -> (RegistrationCode, redeemed_at|None)。

    只认核销痕迹：CodeRedemption 核销记录为主，RegistrationCode 的
    used_by CSV 兜底（核销记录表上线前的老记录）。这是「谁用过白名单码」
    的唯一来源——名单、回收与各横切豁免（活力等）都从这里出发，痕迹
    本身不等于仍生效，是否生效由 _whitelist_status 现算。
    """
    codes_by_id = {
        c.id: c
        for c in db.query(models.RegistrationCode).filter(
            models.RegistrationCode.code_type == CODE_TYPE_WHITELIST).all()
    }
    if not codes_by_id:
        return {}
    found = {}  # user_id -> (code, redeemed_at)
    rows = (
        db.query(models.CodeRedemption)
        .filter(models.CodeRedemption.code_kind == REDEMPTION_KIND_REG,
                models.CodeRedemption.code_id.in_(list(codes_by_id)))
        .all()
    )
    for r in rows:
        found.setdefault(r.user_id, (codes_by_id[r.code_id], r.created_at))
    for c in codes_by_id.values():
        for part in str(c.used_by or "").split(","):
            part = part.strip()
            if part.isdigit():
                found.setdefault(int(part), (c, None))
    return found


def is_whitelist_account(db: Session, user: models.WebUser) -> bool:
    """该账号当前是否为生效中的白名单（永久）账号。

    与 whitelist_accounts 名单同一口径：有白名单码核销痕迹（_whitelist_traces），
    且 _whitelist_status 现算永久仍在位（is_permanent_active，现为订阅
    长期一处；公益资格与查看凭证两处于此前已先后删除）。
    管理端回收后永久被置到期，本判定随即为 False。「谁是永久账号」
    全站只此一份定义，其他机制只许复用本函数，不许另立名单。
    """
    if user is None:
        return False
    if user.id not in _whitelist_traces(db):
        return False
    return _whitelist_status(db, user, datetime.now())["is_permanent_active"]


def whitelist_account_ids(db: Session) -> set:
    """当前生效中的白名单账号 id 集合（口径同 is_whitelist_account）。

    供批量场景（如每日活力扣减）一次性取豁免集合，避免逐人查痕迹。
    """
    traces = _whitelist_traces(db)
    if not traces:
        return set()
    now = datetime.now()
    out = set()
    for uid in traces:
        user = db.query(models.WebUser).filter(
            models.WebUser.id == uid).first()
        if user is not None and _whitelist_status(
                db, user, now)["is_permanent_active"]:
            out.add(uid)
    return out


def whitelist_accounts(db: Session) -> list:
    """已核销白名单码的账号名单（管理端查看/回收用）。

    来源只认核销痕迹（_whitelist_traces）。用户不存在（已删号）
    的痕迹跳过。状态按当前三处实际值现算，不存第二份状态。
    """
    found = _whitelist_traces(db)
    now = datetime.now()
    out = []
    for user_id in sorted(found):
        user = db.query(models.WebUser).filter(
            models.WebUser.id == user_id).first()
        if user is None:
            continue
        code, redeemed_at = found[user_id]
        row = {
            "user_id": user.id,
            "username": user.username,
            "code": code.code,
            "redeemed_at": redeemed_at.isoformat() if redeemed_at else None,
        }
        row.update(_whitelist_status(db, user, now))
        out.append(row)
    return out


def revoke_whitelist_account(db: Session, user_id: int) -> Optional[dict]:
    """回收某账号的永久资格：长期订阅一并到期（不提交，调用方提交）。

    只动长期（>50 年）的那条订阅；用户正常购买/续费的有限期权益
    不在回收范围。（原公益资格与查看凭证两处均已下线。）
    返回回收后的名单行；用户不存在返回 None。
    """
    user = db.query(models.WebUser).filter(
        models.WebUser.id == user_id).first()
    if user is None:
        return None
    now = datetime.now()
    past = now - timedelta(seconds=1)
    for sub in (db.query(models.UserSubscription)
                .filter(models.UserSubscription.user_id == user_id,
                        models.UserSubscription.status == "active",
                        models.UserSubscription.end_date
                        > now + timedelta(days=LONGTERM_SUB_MIN_DAYS)).all()):
        sub.end_date = past
    db.flush()
    from backend import entitlements as _entitlements

    _entitlements.invalidate(user_id=user_id)
    code_str = None
    redeemed_at = None
    for item in whitelist_accounts(db):
        if item["user_id"] == user_id:
            code_str = item["code"]
            redeemed_at = item["redeemed_at"]
            break
    result = {
        "user_id": user.id,
        "username": user.username,
        "code": code_str,
        "redeemed_at": redeemed_at,
    }
    result.update(_whitelist_status(db, user, datetime.now()))
    return result


# ==================== 白名单创世编号 / 专属身份（2026-11-02） ====================

# 白名单固定专属称号（独一无二体验包·身份组：本期只落白名单这一个
# 固定称号的展示，不建整套称号系统）。
WHITELIST_TITLE = "创世元老"


def ensure_whitelist_serials(db: Session) -> dict:
    """给所有已有白名单核销痕迹、但还没有创世编号的账号补号（幂等）。

    顺序 = 成为白名单的先后：以每人最早一次核销时间（CodeRedemption）
    为准；只有 used_by 老痕迹（无核销记录行）的按码创建时间排；同刻以
    user_id 定序。已分配的编号永不变更、永不复用（回收不放号，本函数
    只增不改）。本函数自提交；
    并发下靠 whitelist_serials 的 user_id / serial 双唯一约束兜底，
    撞约束整体回滚后按最新状态重算，最多三轮；三轮未成则返回当前
    已落库状态，剩余的下次调用再补，不抛错拖垮主流程。
    返回 {user_id: serial}（含此前已分配的）。
    """
    for _attempt in range(3):
        traces = _whitelist_traces(db)
        if not traces:
            return {}
        existing = {
            row.user_id: row.serial
            for row in db.query(models.WhitelistSerial).all()
        }
        missing = [uid for uid in traces if uid not in existing]
        if not missing:
            return existing
        # 每人最早一次核销时间（同一人多次核销时 _whitelist_traces 的
        # setdefault 取到哪次不确定，编号顺序只认最早那次，单独现算）
        code_ids = {
            c.id for c in db.query(models.RegistrationCode).filter(
                models.RegistrationCode.code_type == CODE_TYPE_WHITELIST).all()
        }
        earliest = {}
        if code_ids:
            for uid, first_at in (
                db.query(models.CodeRedemption.user_id,
                         func.min(models.CodeRedemption.created_at))
                .filter(models.CodeRedemption.code_kind == REDEMPTION_KIND_REG,
                        models.CodeRedemption.code_id.in_(list(code_ids)))
                .group_by(models.CodeRedemption.user_id).all()
            ):
                earliest[uid] = first_at

        def _sort_key(uid):
            code, redeemed_at = traces[uid]
            when = earliest.get(uid) or redeemed_at or code.created_at
            return (when or datetime.min, uid)

        missing.sort(key=_sort_key)
        next_serial = (max(existing.values()) if existing else 0) + 1
        try:
            for uid in missing:
                db.add(models.WhitelistSerial(
                    user_id=uid, serial=next_serial))
                existing[uid] = next_serial
                next_serial += 1
            db.commit()
            return existing
        except IntegrityError:
            db.rollback()
    return {
        row.user_id: row.serial
        for row in db.query(models.WhitelistSerial).all()
    }


def whitelist_serial_for(db: Session, user_id) -> Optional[int]:
    """某账号已分配的创世编号（裸查，不看当前是否生效）；未分配返回 None。"""
    if user_id is None:
        return None
    row = (db.query(models.WhitelistSerial)
           .filter(models.WhitelistSerial.user_id == user_id).first())
    return row.serial if row is not None else None


def whitelist_identity_payload(db: Session, user: models.WebUser) -> Optional[dict]:
    """个人页展示用的白名单专属身份（徽章/称号/创世编号）；非生效白名单返回 None。

    判定只复用 is_whitelist_account（全站唯一口径，不另立名单）；
    编号缺失时先按痕迹顺序补号再读，保证存量用户首次打开个人页
    就拿到正确编号。编号行在、但账号已被回收时返回 None（只下线
    展示，号保留不放出）。
    """
    if user is None or not is_whitelist_account(db, user):
        return None
    serial = whitelist_serial_for(db, user.id)
    if serial is None:
        ensure_whitelist_serials(db)
        serial = whitelist_serial_for(db, user.id)
    if serial is None:
        return None
    return {
        "serial": serial,
        "title": WHITELIST_TITLE,
        "label": f"No.{serial}",
    }


def classify_invalid_code(db: Session, user: Optional[models.WebUser], raw: str) -> Optional[dict]:
    """只读判定一张码是否处于「明确无效」状态（不核销、不写库）。

    命中返回 {"error_code": ..., "message": ...}，未命中返回 None。
    供核销端点在限流拒绝时兜底：码的状态已经确定时（已被使用 / 已停用 /
    已过期 / 不存在 / 指名他人 / 自己已用过），把业务文案给用户，不用
    一句 429「操作过于频繁」把真原因盖掉。
    蜜罐码故意返回 None——必须走正常核销流程触发封禁与安全日志，
    不能在这里提前短路，更不能暴露它与普通无效码的区别。
    """
    raw = (raw or "").strip()
    if not raw:
        return None
    code = find_reg_code(db, raw)
    if code is None:
        preview = preview_code(db, raw, user.username if user else None)
        if preview.get("kind") == "unknown":
            return {"error_code": CODE_ERROR_NOT_FOUND,
                    "message": preview.get("message") or "卡码不存在"}
        return None
    if is_honeypot(code):
        return None
    error_code = reg_code_error_code(code)
    if error_code:
        return {"error_code": error_code, "message": reg_code_error(code)}
    if (code.target_username and user is not None
            and len(find_users_by_username_ci(db, code.target_username)) > 1):
        return {"error_code": CODE_ERROR_NAMED_OTHER,
                "message": "该卡码的指名账号不唯一，请联系管理员处理"}
    if (code.target_username and user is not None
            and code.target_username.strip().lower() != (user.username or "").lower()):
        return {"error_code": CODE_ERROR_NAMED_OTHER, "message": "该卡码限指定账号使用"}
    if user is not None and user_already_redeemed(db, REDEMPTION_KIND_REG, code, user.id):
        return {"error_code": CODE_ERROR_SELF_USED,
                "message": "你已经使用过这张卡码（每个账号每张码限用一次）"}
    return None
