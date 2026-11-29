"""邀请关系本体：邀请码白名单 / 次数 / 有效期 / 幂等 + 注册渠道归因 + 管理端码管理

全部离线：临时内存 SQLite（**不碰任何生产库/真实配置**），不发网络请求、不起服务。

钉住的是几件容易写错的事：

1. **邀请只落关系、不发邀请人奖励**：推广奖励（邀请成功给邀请人发会员
   天数）已于 2026-11-29 整套删除；邀请人的回报只剩好友付费返利
   （invite_rebate，另一套账）。InvitationRecord.reward_points 恒 0。
2. **邀请关系幂等**：同一个被邀请人只能建立一次关系，重复调用不二次占名额。
3. **归因只认真实成立的邀请**：码无效/白名单未命中时不得记成 invitation；
   卡密进门优先级高于邀请码。

另附管理端口径：邀请码批量生成/改配/作废（可逆）与 list_users 渠道筛选。

（本文件由 test_promotion.py 于 2026-11-29 推广奖励删除时改名瘦身：
推广专项用例随机制一并删除，邀请本体用例保留。）"""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend import models, realms, register_channel
from backend.api import admin as admin_api
from backend.api import admin_ops
from backend.api.invitation import apply_invitation
from backend.integrations import store


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    models.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    # store 的热读缓存是进程级全局的：不清掉会把上一个用例的库态带进来
    store.invalidate()
    try:
        yield session
    finally:
        session.close()
        store.invalidate()


def _user(db, username, *, is_staff=False, channel=None):
    user = models.WebUser(
        username=username, password_hash="x", is_staff=is_staff,
        register_channel=channel,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _code(db, owner, *, code="INVITE001", max_uses=0, whitelist="", expires_at=None,
          is_active=True, use_count=0):
    row = models.InvitationCode(
        code=code, user_id=owner.id, max_uses=max_uses, use_count=use_count,
        reward_points=0, whitelist=whitelist, expires_at=expires_at, is_active=is_active,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


# ===========================================================================
# 1. 邀请只落关系：不发邀请人奖励（推广奖励已于 2026-11-29 整套删除）
# ===========================================================================

def test_apply_invitation_pays_inviter_nothing(db):
    """推广奖励删除后：邀请成功只建立关系，邀请人奖励恒 0、
    记录 reward_points 恒 0（返利走 invite_rebate 的另一套账）。"""
    inviter = _user(db, "boss")
    invitee = _user(db, "newbie")
    _code(db, inviter)

    result = apply_invitation(db, invitee, "INVITE001")
    db.commit()

    assert result["applied"] is True
    assert result["inviter_reward"] == 0
    rec = db.query(models.InvitationRecord).filter_by(invitee_id=invitee.id).one()
    assert rec.reward_points == 0


# ===========================================================================
# 2. 邀请码：白名单 / 次数 / 有效期 / 幂等
# ===========================================================================

def test_apply_invitation_whitelist_blocks_others(db):
    inviter = _user(db, "boss")
    _code(db, inviter, whitelist="bob, carol")
    carol = _user(db, "mallory")

    result = apply_invitation(db, carol, "INVITE001")
    db.commit()

    assert result["applied"] is False
    assert db.query(models.InvitationRecord).count() == 0


def test_apply_invitation_whitelist_hit_is_case_insensitive(db):
    inviter = _user(db, "boss")
    _code(db, inviter, whitelist="  BOB , carol ")
    bob = _user(db, "BoB")

    assert apply_invitation(db, bob, "INVITE001")["applied"] is True
    db.commit()
    # 白名单命中即建立关系；邀请人奖励（推广奖励）已于 2026-11-29 删除（恒 0）


def test_apply_invitation_empty_whitelist_means_unlimited(db):
    inviter = _user(db, "boss")
    _code(db, inviter, whitelist="   ")
    for name in ("u1", "u2"):
        assert apply_invitation(db, _user(db, name), "INVITE001")["applied"] is True
        db.commit()


def test_apply_invitation_respects_max_uses_and_expiry(db):
    inviter = _user(db, "boss")
    _code(db, inviter, max_uses=1)
    assert apply_invitation(db, _user(db, "u1"), "INVITE001")["applied"] is True
    db.commit()
    assert apply_invitation(db, _user(db, "u2"), "INVITE001")["applied"] is False

    _code(db, inviter, code="INVITE002", expires_at=datetime.now() - timedelta(days=1))
    assert apply_invitation(db, _user(db, "u3"), "INVITE002")["applied"] is False


def test_apply_invitation_is_idempotent(db):
    """重复调用不得二次发奖（既有关系的口径）"""
    inviter = _user(db, "boss")
    _code(db, inviter)
    invitee = _user(db, "newbie")

    assert apply_invitation(db, invitee, "INVITE001")["applied"] is True
    db.commit()
    first_uses = db.query(models.InvitationCode).filter_by(code="INVITE001").one().use_count

    assert apply_invitation(db, invitee, "INVITE001")["applied"] is False
    db.commit()

    assert db.query(models.InvitationRecord).count() == 1
    assert db.query(models.InvitationCode).filter_by(code="INVITE001").one().use_count \
        == first_uses


# ===========================================================================
# 3. 注册渠道归因
# ===========================================================================

def test_register_channel_normalize_and_labels():
    assert register_channel.normalize(" CODE ") == register_channel.CODE
    assert register_channel.normalize("weird") == register_channel.UNKNOWN
    assert register_channel.normalize(None) == register_channel.UNKNOWN
    assert register_channel.label_of(None) == "未记录"
    assert register_channel.label_of("") == "未记录"
    assert register_channel.label_of("open") == "开放注册"
    assert register_channel.UNKNOWN not in register_channel.ALL


def test_register_channel_priority():
    """admin > code > invitation > open；邀请码没成立不得记 invitation"""
    # 卡密进门 + 邀请码成立 → 卡密赢（更硬的凭据）
    assert register_channel.resolve(register_channel.CODE, True) == register_channel.CODE
    # 管理员建号 → 永远是 admin
    assert register_channel.resolve(register_channel.ADMIN, True) == register_channel.ADMIN
    # 开放注册 + 邀请码成立 → 升为 invitation
    assert register_channel.resolve(register_channel.OPEN, True) == register_channel.INVITATION
    # 开放注册 + 邀请码无效/被拒 → 仍是 open
    assert register_channel.resolve(register_channel.OPEN, False) == register_channel.OPEN
    # 认不出的入口值 + 无邀请 → 未记录，不硬猜
    assert register_channel.resolve("junk", False) == register_channel.UNKNOWN
    assert register_channel.resolve("", False) == register_channel.UNKNOWN


def test_apply_invitation_failure_does_not_mark_invitation(db):
    """码无效时 resolve(OPEN, False) 必须留在 open"""
    inviter = _user(db, "boss")
    _user(db, "newbie", channel=register_channel.OPEN)
    assert apply_invitation(db, db.query(models.WebUser).filter_by(
        username="newbie").one(), "NOSUCHCODE")["applied"] is False


def test_list_users_filters_by_channel(db):
    _user(db, "a_admin", channel=register_channel.ADMIN)
    _user(db, "b_code", channel=register_channel.CODE)
    _user(db, "c_invite", channel=register_channel.INVITATION)
    _user(db, "d_open", channel=register_channel.OPEN)
    _user(db, "e_legacy")                      # NULL = 存量未记录
    _user(db, "f_blank", channel="")            # 空串同样算未记录
    admin = _user(db, "root", is_staff=True)

    def call(**kwargs):
        return admin_api.list_users(
            current_admin=admin, db=db, search="", active=None,
            limit=200, offset=0, **kwargs)

    assert call()["total"] == 7                      # 6 个测试号 + 管理员自己
    assert [u["username"] for u in call(channel="code")["users"]] == ["b_code"]
    assert sorted(u["username"] for u in call(channel=register_channel.ADMIN)["users"]) \
        == ["a_admin"]
    legacy = call(channel=admin_api.UNRECORDED_CHANNEL)["users"]
    # root 是直接造的（没走注册），所以它也属于「未记录」
    assert sorted(u["username"] for u in legacy) == ["e_legacy", "f_blank", "root"]
    # 非法值兜底成「未记录」，不得因为前端传错就把整页查空
    assert call(channel="not-a-channel")["total"] == 3

    labels = {u["username"]: u["register_channel_label"] for u in call()["users"]}
    assert labels["root"] == "未记录"                 # 管理员自己没归因（未走注册）
    assert labels["b_code"] == "卡密注册"
    assert labels["e_legacy"] == "未记录"
    assert labels["f_blank"] == "未记录"
    values = {c["value"] for c in call()["channels"]}
    assert values == set(register_channel.ALL) | {admin_api.UNRECORDED_CHANNEL}


# ===========================================================================
# 4. 管理端：邀请码批量生成 / 改配 / 作废（可逆）
# ===========================================================================

def test_generate_invitation_codes_batch(db):
    admin = _user(db, "root", is_staff=True)
    owner = _user(db, "boss")

    out = admin_ops.generate_invitation_codes(
        request=admin_ops.InvitationCodeGenerateRequest(
            owner_user_id=owner.id, count=5, max_uses=3, expires_days=30,
            whitelist=" Alice，Bob , alice ",
        ),
        current_admin=admin, db=db,
    )
    assert out["success"] is True
    assert len(out["codes"]) == 5
    assert len({c["code"] for c in out["codes"]}) == 5        # 批内不重号
    for item in out["codes"]:
        assert item["state"] == "active"
        assert item["max_uses"] == 3 and item["remaining"] == 3
        assert item["whitelist"] == ["alice", "bob"]          # 去重 + 小写
        assert item["owner_username"] == "boss"
        # 29~30 天都算对：days_left 是按整天向下取整的
        assert 29 <= item["expires_days_left"] <= 30

    assert db.query(models.InvitationCode).count() == 5
    audit = db.query(models.AdminLog).filter(
        models.AdminLog.action == "generate_invitation_codes").first()
    assert audit is not None


def test_generate_invitation_codes_unlimited_and_permanent(db):
    admin = _user(db, "root", is_staff=True)
    owner = _user(db, "boss")
    out = admin_ops.generate_invitation_codes(
        request=admin_ops.InvitationCodeGenerateRequest(
            owner_user_id=owner.id, count=1, max_uses=0, expires_days=0),
        current_admin=admin, db=db,
    )
    item = out["codes"][0]
    assert item["remaining"] is None          # None = 不限，不要显示 0
    assert item["expires_at"] is None
    assert item["whitelist"] == []


def test_generate_invitation_codes_unknown_owner_is_404(db):
    from fastapi import HTTPException

    admin = _user(db, "root", is_staff=True)
    with pytest.raises(HTTPException) as err:
        admin_ops.generate_invitation_codes(
            request=admin_ops.InvitationCodeGenerateRequest(owner_user_id=999, count=1),
            current_admin=admin, db=db,
        )
    assert err.value.status_code == 404


def test_update_and_revoke_invitation_code_are_reversible(db):
    admin = _user(db, "root", is_staff=True)
    owner = _user(db, "boss")
    code = _code(db, owner, code="CHAN0001", max_uses=10, whitelist="a")

    out = admin_ops.update_invitation_code(
        code.id,
        request=admin_ops.InvitationCodeUpdateRequest(max_uses=2, expires_days=0,
                                                      whitelist="B, c", is_active=False),
        current_admin=admin, db=db,
    )["code"]
    assert out["max_uses"] == 2
    assert out["expires_at"] is None                       # 0 = 永不过期
    assert out["whitelist"] == ["b", "c"]
    assert out["state"] == "revoked"

    # 作废只翻 is_active，不删行：已有的邀请关系还指着这张码
    revoked = admin_ops.revoke_invitation_codes(
        request=admin_ops.InvitationCodeRevokeRequest(ids=[code.id]),
        current_admin=admin, db=db,
    )
    assert revoked["count"] == 1
    assert db.query(models.InvitationCode).count() == 1
    assert apply_invitation(db, _user(db, "late"), "CHAN0001")["applied"] is False

    # 可逆：重新启用 + 清掉白名单后就能用了
    admin_ops.update_invitation_code(
        code.id, request=admin_ops.InvitationCodeUpdateRequest(
            is_active=True, whitelist=""),
        current_admin=admin, db=db,
    )
    assert apply_invitation(db, _user(db, "late2"), "CHAN0001")["applied"] is True


def test_list_invitation_codes_summary_and_states(db):
    admin = _user(db, "root", is_staff=True)
    owner = _user(db, "boss")
    _code(db, owner, code="AAA00001", max_uses=1, use_count=1)          # 已用完
    _code(db, owner, code="AAA00002", expires_at=datetime.now() - timedelta(days=1))  # 已过期
    _code(db, owner, code="BBB00003", is_active=False)                  # 已作废
    _code(db, owner, code="BBB00004", max_uses=5, use_count=2)          # 可用

    def call(**kwargs):
        params = {"keyword": "", "owner_user_id": None, "state": "",
                  "limit": 100, "offset": 0}
        params.update(kwargs)
        return admin_ops.list_invitation_codes(
            current_admin=admin, db=db, **params)

    full = call()
    assert full["total"] == 4
    assert full["summary"]["total"] == 4
    assert full["summary"]["used_up"] == 1
    assert full["summary"]["expired"] == 1
    assert full["summary"]["revoked"] == 1
    assert full["summary"]["active"] == 1
    assert full["summary"]["uses"] == 3

    # 默认按 id 倒序（新的在前）
    assert [c["code"] for c in call()["codes"]][:2] == ["BBB00004", "BBB00003"]
    assert sorted(c["code"] for c in call(keyword="aaa")["codes"]) \
        == ["AAA00001", "AAA00002"]
    assert [c["code"] for c in call(state="active")["codes"]] == ["BBB00004"]
    assert [c["code"] for c in call(owner_user_id=owner.id, state="revoked")["codes"]] \
        == ["BBB00003"]
    assert call(owner_user_id=999999)["total"] == 0
    used = next(c for c in call()["codes"] if c["code"] == "AAA00001")
    assert used["remaining"] == 0
    assert used["state_label"] == "已用完"


def test_default_realm_still_claimable(db):
    """兜底建服路径：realms.claim(None) 能建出/取到当前服"""
    assert realms.claim(db, None) == realms.active_realm(db).id
