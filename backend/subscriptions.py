"""订阅有效性判定与付费墙（全站单一事实来源）

订阅行（UserSubscription.status）不会随时间自动翻转为 expired，
因此「是否会员」统一按 end_date 现算，避免各入口口径不一致。

**一个服一个订阅**：多服部署下，判定必须带上服（``realm_id``）——
甲服的白票不应该能在乙服的 EA 上播放。传入方式：

- 显式参数（EM 管理端 / 用户端按具体服查询时）；
- 否则用**本进程的服**（EA 的进程级解析器，启动时按节点身份安装，见
  ``emby_server/nodes.py`` 与 ``emby_api/main.py``）；
- 都没有时用**当前服**（EM 面板上的门户请求；解析不到服时才退回「不做服过滤」）。

做任何与「能不能看」相关的判断都走 ``can_play`` / ``ensure_playback_allowed``，
不要在业务代码里自己写 ``has_active_subscription``——否则付费墙会到处漏。

付费墙开关：
- SystemConfig["subscription_required"]（布尔，默认 true）是否要求有效订阅才能播放
- SystemConfig["subscription_gate_message"]（字符串，可选）自定义拦截提示文案
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Callable, Optional

from fastapi import HTTPException
from sqlalchemy.orm import Session, joinedload

from backend import models, realms

logger = logging.getLogger(__name__)

# 进程级「本进程服务哪个服」的解析器（EA 启动时装上）
_realm_resolver: Optional[Callable[[], Optional[int]]] = None


def set_process_realm_resolver(resolver: Optional[Callable[[], Optional[int]]]) -> None:
    """由 EA 启动流程装上一个「本进程的服」解析器（EM 不装，保持跨服口径）"""
    global _realm_resolver
    _realm_resolver = resolver


def process_realm_id() -> Optional[int]:
    """本进程的服（没装解析器或解析不到时返回 None = 不做服过滤）"""
    if _realm_resolver is None:
        return None
    try:
        return _realm_resolver()
    except Exception as exc:  # noqa: BLE001 — 解析失败不能把播放整体拦住
        logger.warning("解析本进程的服失败（按不过滤处理）: %s", exc)
        return None


def resolve_realm_id(realm_id: Optional[int] = None) -> Optional[int]:
    return realm_id if realm_id is not None else process_realm_id()


def _scoped_realm_id(db: Session, realm_id: Optional[int] = None) -> Optional[int]:
    """把「没指定服」解析成具体服：本进程的服 → 面板当前服

    EM（面板）上的用户端请求没有进程级服，此时按面板当前服判定，
    否则付费墙会因“解析不到服”而退回跨服口径。
    """
    target = resolve_realm_id(realm_id)
    if target is not None:
        return target
    try:
        return realms.active_realm_id(db)
    except Exception as exc:  # noqa: BLE001 — 解析不到服时退回旧口径（不阻断播放）
        logger.warning("解析当前服失败（按不过滤处理）: %s", exc)
        return None


def view_grant(db: Session, user: models.WebUser,
               realm_id: Optional[int] = None) -> bool:
    """用户有没有权限查看某服的 Emby 账号 / 线路（**全站单一事实来源**）

    规则：有效订阅即权限，团队套餐是与个人订阅并列的资格来源
    （active 且未过期的团队，团长与成员凭团队套餐可查看，判定
    单口 ``teams.play_eligible_team``，与 ``can_play`` 同一口径；团队
    无服维度，不做服过滤）。
    判定一律按 ``end_date`` **现算**，不信行上的 status 字段
    （它不会随时间自动翻转，见本模块开头）。

    ``backend/emby_server/portal.py`` 的账号卡与服卡片都调这里——以前那段逻辑
    私有地写在 portal 里，管理端想回答「这个人到底被授权了什么」只能复制一份，
    两份迟早会漂。
    """
    target = _scoped_realm_id(db, realm_id)
    if has_active_subscription(db, user.id, target):  # r49: 用 _scoped 口径（此前 resolve_realm_id；现有调用方下等价）
        return True
    from backend import teams as teams_service

    return teams_service.play_eligible_team(db, user.id) is not None

CONFIG_REQUIRED = "subscription_required"
CONFIG_MESSAGE = "subscription_gate_message"
CONFIG_ALLOW_DOWNLOAD = "allow_download"

DEFAULT_GATE_MESSAGE = "需要有效的会员订阅才能播放，请先开通会员"
DOWNLOAD_GATE_MESSAGE = "当前站点已关闭下载，仅支持在线观看"


def has_active_subscription(db: Session, user_id: int, realm_id: Optional[int] = None) -> bool:
    """是否持有「生效中且未到期」的订阅（可按服判定）"""
    target = resolve_realm_id(realm_id)
    query = db.query(models.UserSubscription).filter(
        models.UserSubscription.user_id == user_id,
        models.UserSubscription.status == "active",
        models.UserSubscription.end_date > datetime.now(),
    )
    if target is not None:
        query = query.filter(models.UserSubscription.realm_id == target)
    return query.first() is not None


def active_subscription(db: Session, user_id: int, realm_id: Optional[int] = None):
    """取一份生效中的订阅（按服；用于展示用户到底买的是哪个服）"""
    target = resolve_realm_id(realm_id)
    query = db.query(models.UserSubscription).filter(
        models.UserSubscription.user_id == user_id,
        models.UserSubscription.status == "active",
        models.UserSubscription.end_date > datetime.now(),
    )
    if target is not None:
        query = query.filter(models.UserSubscription.realm_id == target)
    return query.order_by(models.UserSubscription.end_date.desc()).first()


def _config_value(db: Session, key: str) -> Optional[str]:
    row = db.query(models.SystemConfig).filter(models.SystemConfig.key == key).first()
    return row.value if row else None


def subscription_required(db: Session) -> bool:
    """付费墙是否开启（缺省开启：项目默认按会员制运营）"""
    raw = _config_value(db, CONFIG_REQUIRED)
    if raw is None or str(raw).strip() == "":
        return True
    return str(raw).strip().lower() == "true"


def realm_requires_subscription(db: Session, realm_id: Optional[int] = None) -> bool:
    """是否要会员才能看：全站统一走全局付费墙开关（``realm_id`` 仅为签名兼容保留）"""
    return subscription_required(db)


def gate_message(db: Session) -> str:
    raw = _config_value(db, CONFIG_MESSAGE)
    text = (raw or "").strip()
    return text or DEFAULT_GATE_MESSAGE


def can_play(db: Session, user: models.WebUser, realm_id: Optional[int] = None) -> bool:
    """是否放行播放：管理员始终放行；付费墙关闭时全员放行

    订阅判定保持原有口径（显式服 / 本进程的服，不拿面板当前服去做回退）。
    家庭子账号看主账号的订阅（子账号没有自己的订阅）：经
    backend/sub_accounts 的有效账号解析后仍走本函数的同一判定，
    不另立标准（懒引防循环导入）；另对子账号追加一条权益判定——
    主账号当前套餐须声明 sub_account_limit>0，降到无子账号权益
    的档时子账号同步不可播（口径见 backend/sub_accounts.py）。
    团队套餐是与个人订阅并列的资格来源（2026-11-18 团队批 4）：
    active 且未过期的团队，团长与成员凭团队套餐可播（判定单口
    teams.play_eligible_team）；购团时旧个人订阅已被抵扣置到期，
    不接这条团长本人都会断播。
    """
    if getattr(user, "is_staff", False):
        return True
    if not subscription_required(db):
        return True
    from backend import sub_accounts
    from backend import teams as teams_service

    # 成员自身有效期上限已过（2026-12-02）：挂靠账号（家庭子账号/
    # 团队成员）一律拒播，优先于团队资格与主账号订阅两条来源；
    # 判定单口 sub_accounts.member_expired。
    if sub_accounts.is_sub_account(user) \
            and sub_accounts.member_expired(user):
        return False
    if teams_service.play_eligible_team(db, user.id) is not None:
        return True
    if not has_active_subscription(
            db, sub_accounts.effective_user_id(db, user),
            resolve_realm_id(realm_id)):
        return False
    if sub_accounts.is_sub_account(user):
        # 子账号的播放资格含一条权益判定：主账号**当前套餐**须声明
        # 子账号权益（sub_account_limit>0，与创建上限同一个键、同
        # 一个单口）。主账号降到无子账号权益的档时子账号同步不可
        # 播——「权益读主账号当前套餐」的机械结果，不另设规则；
        # limit 只是变小（仍 >0）时存量子账号照常可播、不逐个卡位。
        return sub_accounts.sub_account_limit(
            db, sub_accounts.effective_user(db, user)) > 0
    return True


def ensure_playback_allowed(db: Session, user: models.WebUser,
                           realm_id: Optional[int] = None) -> None:
    """播放前校验：未订阅时抛 403（前端据此展示付费墙引导）

    ``realm_id`` 留空时按**本进程的服**判定（EA 上就是这台机器所属的服）。
    """
    if not can_play(db, user, realm_id):
        raise HTTPException(status_code=403, detail=gate_message(db))


def download_allowed(db: Session, realm_id: Optional[int] = None) -> bool:
    """本站点是否允许下载（缺省允许；关闭后第三方播放器触发的下载一并拦下）

    两层：全局开关（``allow_download`` 配置）与**该服的下载策略**——
    该服单独配了策略时以策略为准，没配时跟随全局开关。
    """
    raw = _config_value(db, CONFIG_ALLOW_DOWNLOAD)
    global_allowed = True if raw is None or str(raw).strip() == "" else str(raw).strip().lower() == "true"
    if not global_allowed:
        return False
    target = _scoped_realm_id(db, realm_id)
    policy = realms.download_policy_of(db, target)
    if policy is not None:
        return bool(policy)
    return True


def ensure_download_allowed(db: Session, user: models.WebUser,
                            realm_id: Optional[int] = None,
                            request=None) -> None:
    """下载前校验：站点/该服关闭下载时抛 403（管理员依然放行，便于排查）

    ``request`` 带上下载策略网关（``DownloadGuardMiddleware``）已经判过的结论时直接复用：
    下载类请求「中间件判一遍、路由再判一遍」查的是同一件事（全局开关 + 该服策略），
    网关判过就不必重查。不传 ``request`` 或网关没给出结论时行为与以前完全一致。
    """
    state = getattr(request, "state", None) if request is not None else None
    if realm_id is None and state is not None and getattr(state, "download_allowed_by_guard", False):
        return
    if getattr(user, "is_staff", False):
        return
    if download_allowed(db, realm_id):
        return
    raise HTTPException(status_code=403, detail=download_gate_message(db, realm_id))


def download_gate_message(db: Session, realm_id: Optional[int] = None) -> str:
    """下载被拦时的提示文案（``realm_id`` 仅为签名兼容保留）"""
    return DOWNLOAD_GATE_MESSAGE


__all__ = [
    "CONFIG_REQUIRED",
    "CONFIG_MESSAGE",
    "CONFIG_ALLOW_DOWNLOAD",
    "DEFAULT_GATE_MESSAGE",
    "DOWNLOAD_GATE_MESSAGE",
    "active_subscription",
    "has_active_subscription",
    "process_realm_id",
    "realm_requires_subscription",
    "resolve_realm_id",
    "set_process_realm_resolver",
    "subscription_required",
    "gate_message",
    "can_play",
    "ensure_playback_allowed",
    "view_grant",
    "download_allowed",
    "download_gate_message",
    "ensure_download_allowed",
]
