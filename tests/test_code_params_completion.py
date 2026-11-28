"""卡码参数补全（管理端改版第 1 批·后端，2026-11-29）专项测试。

批准口径（用户 2026-11-29 亲定）：
- 新做三项：生效起始时间 starts_at、批次命名 batch_name、用户级限领 per_user_limit。
- 管理侧缺口：batch_id 进 DTO 且可按批筛选；批次维度管理（批次列表聚合、
  按批批量停用、按批导出）；PATCH 改备注/改归属服后端完备性（端点已有，回归钉住）。
- 邀请码侧只做批次字段对齐（batch_id/batch_name 进 DTO 与可筛），不改邀请业务语义。

per_user_limit 与「一人一批一码」硬规则的关系（实现口径，见 backend/codes.py）：
现行硬规则（同批一人只许一张，CodeBatchClaim 唯一约束）不因新参数削弱——
per_user_limit 只作更细粒度上限与纵深校验，有效上限恒为 1；本文件用
test_per_user_limit_cannot_relax_hard_rule 钉住这条回归。

用内存 SQLite，不碰生产库。
"""
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend import codes, models
from backend.api import admin_ops as ops


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    models.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    session.add(models.ServerRealm(name="默认服", slug="main", is_active=True))
    session.add(models.ServerRealm(name="乙服", slug="sub", is_active=True))
    session.commit()
    yield session
    session.close()


@pytest.fixture()
def admin(db):
    u = models.WebUser(username="boss", password_hash="x",
                       is_staff=True, is_active=True)
    db.add(u)
    db.commit()
    return u


def _user(db, username):
    u = models.WebUser(username=username, password_hash="x", is_active=True)
    db.add(u)
    db.commit()
    return u


@pytest.fixture()
def grant_calls(db, monkeypatch):
    """会员天数发放打桩并计数（与 test_code_batch_limit 同口径）。"""
    calls = []

    def _fake_grant(db_, user, days, target):
        calls.append((user.id, days))
        return type("S", (), {"end_date": datetime.now()})()

    monkeypatch.setattr(codes, "grant_membership_days", _fake_grant)
    monkeypatch.setattr(codes, "code_realm_id", lambda *a, **k: None)
    monkeypatch.setattr(codes, "realm_label", lambda *a, **k: "主服")
    return calls


def _gen_request(**overrides):
    payload = {"count": 2, "code_type": 2, "days": 30}
    payload.update(overrides)
    return ops.CodeGenerateRequest(**payload)


def _reg_code(db, raw, **kw):
    code = models.RegistrationCode(code=raw, max_uses=1, is_active=True, **kw)
    db.add(code)
    db.commit()
    return code


# ==================== 生成端点：新参数落库 ====================


def test_generate_persists_new_batch_params(db, admin):
    """starts_at / batch_name / per_user_limit 随批写入每张码，响应回带批次字段"""
    starts = datetime.now() + timedelta(days=7)
    res = ops.generate_codes(
        _gen_request(starts_at=starts, batch_name="2026 春节活动", per_user_limit=2),
        admin, db)
    assert res["batch_id"]
    assert res["batch_name"] == "2026 春节活动"
    assert res["per_user_limit"] == 2
    assert res["starts_at"] is not None

    rows = db.query(models.RegistrationCode).all()
    assert len(rows) == 2
    for row in rows:
        assert row.batch_id == res["batch_id"]
        assert row.batch_name == "2026 春节活动"
        assert row.per_user_limit == 2
        assert row.starts_at is not None
        assert abs((row.starts_at - starts).total_seconds()) < 2


def test_generate_rejects_starts_at_not_before_expiry(db, admin):
    """生效时间晚于过期时间 = 一张永远用不了的码，生成阶段直接拒绝"""
    with pytest.raises(HTTPException) as exc:
        ops.generate_codes(
            _gen_request(starts_at=datetime.now() + timedelta(days=3),
                         expires_days=1),
            admin, db)
    assert exc.value.status_code == 400
    assert db.query(models.RegistrationCode).count() == 0


def test_generate_defaults_leave_new_fields_null(db, admin):
    """不传新参数时行为与升级前一致：三列为 NULL、批次仍自动生成"""
    res = ops.generate_codes(_gen_request(), admin, db)
    assert res["batch_id"]
    assert res["batch_name"] is None
    assert res["per_user_limit"] is None
    assert res["starts_at"] is None
    for row in db.query(models.RegistrationCode).all():
        assert row.starts_at is None
        assert row.batch_name is None
        assert row.per_user_limit is None


# ==================== 核销：starts_at 生效门 ====================


def test_redeem_before_starts_at_rejected(db, grant_calls):
    """未到生效时间：明确拒绝（人话＋机器码）、不发奖、不烧码；预览同口径"""
    alice = _user(db, "alice")
    code = _reg_code(db, "REN-FUTURE-1", code_type=codes.CODE_TYPE_RENEW,
                     days=30, batch_id="batch-future",
                     starts_at=datetime.now() + timedelta(days=1))

    result = codes.redeem_code(db, alice, "REN-FUTURE-1")
    assert not result["success"]
    assert result.get("error_code") == codes.CODE_ERROR_NOT_STARTED
    assert "生效" in result["message"]
    db.rollback()
    assert grant_calls == []
    db.refresh(code)
    assert (code.use_count or 0) == 0

    preview = codes.preview_code(db, "REN-FUTURE-1", "alice")
    assert preview["valid"] is False
    assert preview.get("error_code") == codes.CODE_ERROR_NOT_STARTED


def test_redeem_after_starts_at_ok(db, grant_calls):
    """已过生效时间：正常核销发奖"""
    alice = _user(db, "alice")
    _reg_code(db, "REN-STARTED-1", code_type=codes.CODE_TYPE_RENEW, days=30,
              batch_id="batch-started",
              starts_at=datetime.now() - timedelta(days=1))
    assert codes.redeem_code(db, alice, "REN-STARTED-1")["success"]
    db.commit()
    assert len(grant_calls) == 1


# ==================== 核销：per_user_limit 不削弱一人一批一码 ====================


def test_per_user_limit_cannot_relax_hard_rule(db, grant_calls):
    """回归钉子：per_user_limit=5 也不许放宽——同批第二张仍被硬规则拒绝"""
    alice = _user(db, "alice")
    _reg_code(db, "REN-LIM-001", code_type=codes.CODE_TYPE_RENEW, days=30,
              batch_id="batch-lim", per_user_limit=5)
    second = _reg_code(db, "REN-LIM-002", code_type=codes.CODE_TYPE_RENEW,
                       days=30, batch_id="batch-lim", per_user_limit=5)

    assert codes.redeem_code(db, alice, "REN-LIM-001")["success"]
    db.commit()

    result = codes.redeem_code(db, alice, "REN-LIM-002")
    assert not result["success"]
    assert result.get("error_code") == codes.CODE_ERROR_BATCH_LIMIT
    db.rollback()
    assert len(grant_calls) == 1
    db.refresh(second)
    assert (second.use_count or 0) == 0


def test_per_user_limit_one_behaves_like_hard_rule(db, grant_calls):
    """per_user_limit=1（显式写死上限）：同批第二张同样被拒"""
    alice = _user(db, "alice")
    _reg_code(db, "REN-L1-001", code_type=codes.CODE_TYPE_RENEW, days=30,
              batch_id="batch-l1", per_user_limit=1)
    _reg_code(db, "REN-L1-002", code_type=codes.CODE_TYPE_RENEW, days=30,
              batch_id="batch-l1", per_user_limit=1)

    assert codes.redeem_code(db, alice, "REN-L1-001")["success"]
    db.commit()
    result = codes.redeem_code(db, alice, "REN-L1-002")
    assert not result["success"]
    assert result.get("error_code") in (
        codes.CODE_ERROR_BATCH_LIMIT, codes.CODE_ERROR_USER_LIMIT)
    db.rollback()
    assert len(grant_calls) == 1


# ==================== 列表 DTO 与按批筛选 ====================


def test_list_dto_includes_batch_fields_and_filter(db, admin):
    """DTO 补 batch_id/batch_name/starts_at/per_user_limit；list 可按 batch_id 筛"""
    res_a = ops.generate_codes(
        _gen_request(batch_name="甲批", per_user_limit=1), admin, db)
    res_b = ops.generate_codes(_gen_request(count=1, batch_name="乙批"), admin, db)

    listing = ops.list_codes(admin, db, limit=100)
    assert listing["total"] == 3
    dto_a = next(c for c in listing["codes"] if c["batch_id"] == res_a["batch_id"])
    assert dto_a["batch_name"] == "甲批"
    assert dto_a["per_user_limit"] == 1
    assert "starts_at" in dto_a
    assert dto_a["created_by"] == admin.id
    assert dto_a["created_by_name"] == "boss"

    filtered = ops.list_codes(admin, db, batch_id=res_b["batch_id"], limit=100)
    assert filtered["total"] == 1
    assert filtered["codes"][0]["batch_id"] == res_b["batch_id"]


# ==================== 批次维度管理 ====================


def _seed_batches(db):
    _reg_code(db, "REN-A-001", code_type=2, days=30, batch_id="batch-a",
              batch_name="甲批", use_count=1)
    _reg_code(db, "REN-A-002", code_type=2, days=30, batch_id="batch-a",
              batch_name="甲批")
    _reg_code(db, "REN-B-001", code_type=2, days=30, batch_id="batch-b",
              batch_name="乙批")


def test_batches_list_aggregates(db, admin):
    """批次列表：按批聚合总数与已用数，批次名随行带出"""
    _seed_batches(db)
    res = ops.list_code_batches(admin, db, realm_id=0)
    by_id = {b["batch_id"]: b for b in res["batches"]}
    assert by_id["batch-a"]["total"] == 2
    assert by_id["batch-a"]["used"] == 1
    assert by_id["batch-a"]["batch_name"] == "甲批"
    assert by_id["batch-b"]["total"] == 1
    assert res["total"] == 2


def test_batch_disable_stops_whole_batch_only(db, admin):
    """按批批量停用：整批 is_active=False，别的批不受影响；未知批次 404"""
    _seed_batches(db)
    res = ops.disable_code_batch("batch-a", admin, db)
    assert res["disabled"] == 2
    rows_a = db.query(models.RegistrationCode).filter_by(batch_id="batch-a").all()
    assert all(not r.is_active for r in rows_a)
    row_b = db.query(models.RegistrationCode).filter_by(batch_id="batch-b").one()
    assert row_b.is_active

    with pytest.raises(HTTPException) as exc:
        ops.disable_code_batch("no-such-batch", admin, db)
    assert exc.value.status_code == 404


def test_batch_export_plain_text_one_code_per_line(db, admin):
    """按批导出：纯文本、一行一码，只含本批；未知批次 404"""
    _seed_batches(db)
    resp = ops.export_code_batch("batch-a", admin, db)
    assert resp.media_type.startswith("text/plain")
    lines = [ln for ln in resp.body.decode("utf-8").splitlines() if ln.strip()]
    assert lines == ["REN-A-001", "REN-A-002"]

    with pytest.raises(HTTPException) as exc:
        ops.export_code_batch("no-such-batch", admin, db)
    assert exc.value.status_code == 404


# ==================== PATCH 完备性回归（端点已有，钉住口径） ====================


def test_patch_note_and_realm(db, admin):
    """PATCH 改备注/改归属服：未核销可改；已核销禁改服（备注仍可改）"""
    realms = db.query(models.ServerRealm).order_by(models.ServerRealm.id).all()
    code = _reg_code(db, "REN-PATCH-1", code_type=2, days=30,
                     realm_id=realms[0].id)

    res = ops.update_code(code.id, ops.CodeUpdateRequest(
        note="活动码", realm_id=realms[1].id), admin, db)
    assert res["success"]
    db.refresh(code)
    assert code.note == "活动码"
    assert code.realm_id == realms[1].id

    code.use_count = 1
    db.commit()
    with pytest.raises(HTTPException) as exc:
        ops.update_code(code.id, ops.CodeUpdateRequest(
            realm_id=realms[0].id), admin, db)
    assert exc.value.status_code == 400


# ==================== 邀请码侧批次字段对齐 ====================


def test_invitation_codes_batch_alignment(db, admin):
    """邀请码生成整批共用 batch_id 并落 batch_name；DTO 带批次字段；可按批筛"""
    owner = _user(db, "owner1")
    res = ops.generate_invitation_codes(
        ops.InvitationCodeGenerateRequest(
            owner_user_id=owner.id, count=2, batch_name="渠道 A"),
        admin, db)
    assert res["success"]
    batch_ids = {c["batch_id"] for c in res["codes"]}
    assert len(batch_ids) == 1 and None not in batch_ids
    assert all(c["batch_name"] == "渠道 A" for c in res["codes"])

    rows = db.query(models.InvitationCode).all()
    assert len(rows) == 2
    assert all(r.batch_name == "渠道 A" for r in rows)

    listing = ops.list_invitation_codes(admin, db, batch_id=res["codes"][0]["batch_id"])
    assert listing["total"] == 2
    other = ops.list_invitation_codes(admin, db, batch_id="no-such-batch")
    assert other["total"] == 0
