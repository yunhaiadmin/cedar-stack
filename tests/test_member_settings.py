# -*- coding: utf-8 -*-
"""成员级设置专项测试（2026-12-02，团队页添加成员弹窗逐帧对齐批）。

友站「添加新成员」弹窗带四项成员级设置：成员有效期（按天数/指定
日期）、流量额度 (GB)、每月重置日。后端原先没有成员级载体，本批
按 parent 定版语义补齐：

- 有效期＝成员账号自身有效期上限，不得超过主账号订阅到期（团队
  成员钳到团队套餐到期），到期后登录与播放都拒；
- 流量额度＝家庭/团队共享池内的个人月度上限（0/不填＝不限）；
  计量按成员本人日账的腿才拦得住（团队成员归账记本人 → 生效；
  家庭子账号归账记主账号、个人用量无独立计量 → 不误拦）；
- 重置日 1–28＝个人额度周期的锚点日，未设时回落现行锚点；
- 用户名/密码校验仍走全站单口径（注册侧同源 3–32 位 / 至少 6 位），
  本批不改注册侧——规格口径（3–16 位 / 8–64 字节）只在前端表单层
  收紧，服务层保持宽门（见 TeamView 报告的取舍说明）。

隔离：内存 SQLite（StaticPool），不碰真库。
"""
import os

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend import entitlements, models, sub_accounts, subscriptions
from backend import teams as teams_service
from backend import traffic_gate, traffic_quota
from backend.emby_server import models as em
from backend.security import hash_password

GB = 1024 ** 3
PASSWORD = "MemberPass123"


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    models.Base.metadata.create_all(engine)
    em.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    session.add(models.ServerRealm(id=1, name="默认服", slug="main",
                                   is_active=True))
    session.commit()
    try:
        yield session
    finally:
        session.rollback()
        session.close()
        engine.dispose()


@pytest.fixture(autouse=True)
def _clean_caches():
    entitlements._PLAN_SNAPSHOT_CACHE.clear()
    entitlements._USER_PLAN_CACHE.clear()
    traffic_gate.invalidate_cache()
    yield
    entitlements._PLAN_SNAPSHOT_CACHE.clear()
    entitlements._USER_PLAN_CACHE.clear()
    traffic_gate.invalidate_cache()


def _user(db, username, **kw):
    user = models.WebUser(
        username=username, password_hash=hash_password(PASSWORD),
        is_active=True, **kw)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _family(db, days=30, sub_limit=2):
    """主账号＋家庭版套餐（声明子账号权益）＋生效订阅。"""
    parent = _user(db, "famparent")
    plan = models.SubscriptionPlan(
        name="Global 家庭版", price=360, duration_days=30, is_active=True,
        entitlements={"sub_account_limit": sub_limit})
    db.add(plan)
    db.commit()
    now = datetime.now()
    sub = models.UserSubscription(
        user_id=parent.id, plan_id=plan.id, realm_id=None,
        start_date=now, end_date=now + timedelta(days=days),
        status="active")
    db.add(sub)
    db.commit()
    entitlements.invalidate(parent.id)
    return parent, sub


def _team(db, owner, days=90):
    now = datetime.now()
    team = models.Team(
        name="测试团队", owner_id=owner.id, status="active",
        plan_line="global", plan_traffic_gb=10000,
        plan_traffic_bytes=10000 * GB, plan_member_limit=100,
        plan_streams=2, plan_price_fen=1000,
        plan_started_at=now, plan_expires_at=now + timedelta(days=days),
        plan_period_anchor_day=1)
    db.add(team)
    db.commit()
    db.refresh(team)
    db.add(models.TeamMember(team_id=team.id, user_id=owner.id,
                             role="owner"))
    db.commit()
    return team


# ---------------- 家庭子账号：落列与钳制 ----------------

def test_family_create_with_days_sets_expiry(db):
    parent, _sub = _family(db)
    member = sub_accounts.create_sub_account(
        db, parent, "famkid1", PASSWORD, valid_days=10)
    assert member.member_expires_at is not None
    delta = member.member_expires_at - datetime.now()
    assert timedelta(days=9) < delta <= timedelta(days=10)


def test_family_create_expiry_clamped_to_subscription_end(db):
    parent, sub = _family(db, days=30)
    member = sub_accounts.create_sub_account(
        db, parent, "famkid2", PASSWORD, valid_days=365)
    assert member.member_expires_at == sub.end_date


def test_family_create_with_date_mode(db):
    parent, _sub = _family(db)
    target = (datetime.now() + timedelta(days=5)).date()
    member = sub_accounts.create_sub_account(
        db, parent, "famkid3", PASSWORD, valid_until=target.isoformat())
    assert member.member_expires_at.date() == target
    # 指定日期＝当天 23:59:59 到期（整天有效）
    assert member.member_expires_at.hour == 23
    assert member.member_expires_at.minute == 59


def test_family_create_quota_and_reset_day(db):
    parent, _sub = _family(db)
    member = sub_accounts.create_sub_account(
        db, parent, "famkid4", PASSWORD,
        traffic_quota_gb=300, reset_day=2)
    assert member.member_traffic_quota_bytes == 300 * GB
    assert member.member_reset_day == 2


def test_family_create_zero_quota_means_unlimited(db):
    parent, _sub = _family(db)
    member = sub_accounts.create_sub_account(
        db, parent, "famkid5", PASSWORD, traffic_quota_gb=0)
    assert member.member_traffic_quota_bytes is None


def test_family_create_defaults_all_null(db):
    parent, _sub = _family(db)
    member = sub_accounts.create_sub_account(db, parent, "famkid6", PASSWORD)
    assert member.member_expires_at is None
    assert member.member_traffic_quota_bytes is None
    assert member.member_reset_day is None


def test_member_settings_validation(db):
    parent, _sub = _family(db)
    with pytest.raises(sub_accounts.SubAccountError):
        sub_accounts.create_sub_account(
            db, parent, "badkid1", PASSWORD, reset_day=29)
    with pytest.raises(sub_accounts.SubAccountError):
        sub_accounts.create_sub_account(
            db, parent, "badkid2", PASSWORD, reset_day=0)
    with pytest.raises(sub_accounts.SubAccountError):
        sub_accounts.create_sub_account(
            db, parent, "badkid3", PASSWORD, traffic_quota_gb=-5)
    with pytest.raises(sub_accounts.SubAccountError):
        sub_accounts.create_sub_account(
            db, parent, "badkid4", PASSWORD,
            valid_days=10, valid_until="2030-01-01")
    with pytest.raises(sub_accounts.SubAccountError):
        sub_accounts.create_sub_account(
            db, parent, "badkid5", PASSWORD, valid_until="2000-01-01")


def test_management_payload_includes_member_settings(db):
    parent, _sub = _family(db)
    sub_accounts.create_sub_account(
        db, parent, "famkid7", PASSWORD, valid_days=7,
        traffic_quota_gb=100, reset_day=5)
    payload = sub_accounts.management_payload(db, parent)
    item = next(i for i in payload["items"] if i["username"] == "famkid7")
    assert item["member_expires_at"] is not None
    assert item["member_traffic_quota_bytes"] == 100 * GB
    assert item["member_reset_day"] == 5


# ---------------- 有效期到期：播放门禁 ----------------

def test_member_expired_helper(db):
    parent, _sub = _family(db)
    member = sub_accounts.create_sub_account(
        db, parent, "famkid8", PASSWORD, valid_days=10)
    assert sub_accounts.member_expired(member) is False
    member.member_expires_at = datetime.now() - timedelta(minutes=1)
    db.commit()
    assert sub_accounts.member_expired(member) is True


def test_can_play_blocks_expired_family_member(db):
    parent, _sub = _family(db)
    member = sub_accounts.create_sub_account(
        db, parent, "famkid9", PASSWORD, valid_days=10)
    assert subscriptions.can_play(db, member) is True
    member.member_expires_at = datetime.now() - timedelta(minutes=1)
    db.commit()
    assert subscriptions.can_play(db, member) is False


# ---------------- 团队成员：落列、钳制、列表口径 ----------------

def test_team_create_member_with_settings(db):
    owner = _user(db, "teamowner")
    team = _team(db, owner, days=90)
    member = teams_service.create_member(
        db, owner, username="teammate1", password=PASSWORD,
        valid_days=30, traffic_quota_gb=300, reset_day=2)
    assert member.member_expires_at is not None
    assert member.member_expires_at <= team.plan_expires_at
    assert member.member_traffic_quota_bytes == 300 * GB
    assert member.member_reset_day == 2


def test_team_create_member_expiry_clamped_to_plan(db):
    owner = _user(db, "teamowner")
    team = _team(db, owner, days=90)
    member = teams_service.create_member(
        db, owner, username="teammate2", password=PASSWORD, valid_days=3650)
    assert member.member_expires_at == team.plan_expires_at


def test_team_member_payload_prefers_member_settings(db):
    owner = _user(db, "teamowner")
    team = _team(db, owner, days=90)
    member = teams_service.create_member(
        db, owner, username="teammate3", password=PASSWORD,
        valid_days=30, traffic_quota_gb=300, reset_day=2)
    row = teams_service.get_membership(db, member.id)
    payload = teams_service.member_payload(db, team, row)
    assert payload["expires_at"] == member.member_expires_at.isoformat()
    assert payload["traffic_quota_bytes"] == 300 * GB
    assert payload["member_reset_day"] == 2
    # 个人重置日 2 号：当前周期终点是下一個 2 号
    end = date.fromisoformat(payload["reset_date"])
    assert end.day == 2


def test_team_member_payload_defaults_unchanged(db):
    owner = _user(db, "teamowner")
    team = _team(db, owner, days=90)
    member = teams_service.create_member(
        db, owner, username="teammate4", password=PASSWORD)
    row = teams_service.get_membership(db, member.id)
    payload = teams_service.member_payload(db, team, row)
    assert payload["expires_at"] == team.plan_expires_at.isoformat()
    # 无个人额度时仍是团队总流量按上限均分
    assert payload["traffic_quota_bytes"] == (
        team.plan_traffic_bytes // team.plan_member_limit)
    assert payload["member_expires_at"] is None
    assert payload["member_traffic_quota_bytes"] is None
    assert payload["member_reset_day"] is None


def test_team_create_member_settings_validation(db):
    owner = _user(db, "teamowner")
    _team(db, owner)
    with pytest.raises(teams_service.TeamError):
        teams_service.create_member(
            db, owner, username="teammate5", password=PASSWORD, reset_day=31)


def test_can_play_blocks_expired_team_member(db):
    owner = _user(db, "teamowner")
    _team(db, owner, days=90)
    member = teams_service.create_member(
        db, owner, username="teammate6", password=PASSWORD, valid_days=10)
    assert subscriptions.can_play(db, member) is True
    member.member_expires_at = datetime.now() - timedelta(minutes=1)
    db.commit()
    assert subscriptions.can_play(db, member) is False


# ---------------- 个人流量上限：拦截 ----------------

def _usage(db, user_id, day, relay_bytes):
    """日账一行/人/天（唯一约束），重复调用按累加处理。"""
    row = (db.query(em.TrafficUsageDaily)
           .filter(em.TrafficUsageDaily.user_id == user_id,
                   em.TrafficUsageDaily.day == day)
           .first())
    if row is None:
        db.add(em.TrafficUsageDaily(
            user_id=user_id, day=day, relay_bytes=relay_bytes,
            local_bytes=0, direct_plays=0))
    else:
        row.relay_bytes = int(row.relay_bytes or 0) + relay_bytes
    db.commit()


def test_member_cap_exhausted_for_team_member(db):
    owner = _user(db, "teamowner")
    _team(db, owner, days=90)
    member = teams_service.create_member(
        db, owner, username="teammate7", password=PASSWORD,
        traffic_quota_gb=1)
    today = datetime.now().date()
    _usage(db, member.id, today, 512 * 1024 ** 2)
    assert traffic_quota.member_cap_exhausted(db, member.id) is False
    _usage(db, member.id, today, 600 * 1024 ** 2)
    assert traffic_quota.member_cap_exhausted(db, member.id) is True
    # 拦截层（起播判定）同样命中
    assert traffic_gate.user_traffic_exhausted(db, member.id) is True


def test_member_cap_not_applied_without_setting(db):
    owner = _user(db, "teamowner")
    _team(db, owner, days=90)
    member = teams_service.create_member(
        db, owner, username="teammate8", password=PASSWORD)
    _usage(db, member.id, datetime.now().date(), 5 * GB)
    assert traffic_quota.member_cap_exhausted(db, member.id) is False


def test_member_cap_reset_day_moves_period(db):
    owner = _user(db, "teamowner")
    _team(db, owner, days=90)
    member = teams_service.create_member(
        db, owner, username="teammate9", password=PASSWORD,
        traffic_quota_gb=1, reset_day=28)
    # 用量记在上一個周期（重置日 28 号之前的周期段内、团队周期内）
    today = datetime.now().date()
    start, _end = traffic_quota.period_bounds(28, today)
    prev_day = start - timedelta(days=1)
    _usage(db, member.id, prev_day, 2 * GB)
    # 个人周期内无用量 → 未用尽（团队周期口径会把这笔算进去）
    assert traffic_quota.member_cap_exhausted(db, member.id) is False
