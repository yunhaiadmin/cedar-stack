"""管理端改版截图夹具：邀请管理页（仅开发截图用，禁入生产）。

往一个全新的 sqlite 库里种一份「与后端 contract 一致、且内部自洽」的邀请数据，
用来复拍 01-invitations-desktop.png。

后端 contract（backend/api/admin_invitation.py）：
- conversion_rate 是比率 paid/relations（0~1），前端 ×100 显示；
- rebate.credited/pending 是不带 $ 的两位小数美元字符串，前端拼一个 $。

本夹具的目标值（全部自洽，可由接口返回值反推）：
- relations=42、paid_invitees=9 → conversion_rate=0.2143 → 显示 21.4%；
- rebate credited=12.50、pending=3.20（pending_count=2）→ 显示 $12.50 / $3.20；
- invitation_codes 共 128 张（active 96、已用 9 次）。

用法（测试机 muse，见同目录 README.md）：
  SHOT_DB=/tmp/b01-statfix/shot.db \
  DATABASE_TYPE=sqlite DATABASE_URL=sqlite:////tmp/b01-statfix/shot.db \
  SECRET_KEY=<任意长串> ALLOW_EPHEMERAL_SECRET=1 \
  smoke-venv/bin/python scripts/dev/admin-shots/seed_invite_shot.py
"""
import os
import sys
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from backend.database import Base, SessionLocal, engine  # noqa: E402
from backend.security import hash_password  # noqa: E402
import backend.models as models  # noqa: E402

DB_PATH = os.environ.get("SHOT_DB", "/tmp/b01-statfix/shot.db")
ADMIN_PASSWORD = os.environ.get("SHOT_ADMIN_PASSWORD", "ShotAdmin!2026")
if os.path.exists(DB_PATH):
    os.remove(DB_PATH)
    for suffix in ("-wal", "-shm"):
        if os.path.exists(DB_PATH + suffix):
            os.remove(DB_PATH + suffix)

Base.metadata.create_all(bind=engine)

T0 = datetime(2026, 11, 15, 12, 0, 0)          # 邀请记录时间（>7 天前，不触发 burst）
T_CODE = datetime(2026, 11, 20, 10, 0, 0)      # 码生成时间
T_EXP = datetime(2026, 12, 29, 2, 0, 0)         # 批次码有效期（与旧截图一致）
T_EXPIRED = datetime(2026, 11, 1, 0, 0, 0)     # 已过期码

db = SessionLocal()
try:
    admin = models.WebUser(
        username="shotadmin", password_hash=hash_password(ADMIN_PASSWORD),
        email="shot@example.local", is_active=True, is_staff=True,
        admin_role="super",
    )
    xiaye = models.WebUser(username="xiaye", password_hash=hash_password("x"),
                           is_active=True)
    sssvip = models.WebUser(username="sssvip", password_hash=hash_password("x"),
                            is_active=True)
    db.add_all([admin, xiaye, sssvip])
    db.flush()

    friends = []
    for i in range(1, 43):
        u = models.WebUser(username=f"friend{i:02d}",
                           password_hash=hash_password("x"), is_active=True)
        friends.append(u)
    db.add_all(friends)
    db.flush()

    plan = models.SubscriptionPlan(name="Global 国际版", price=Decimal("1.20"),
                                   duration_days=30, is_active=True)
    db.add(plan)
    db.flush()

    # 9 位已付费好友（friend01..09），每人一笔已付订单
    for i, u in enumerate(friends[:9]):
        db.add(models.SubscriptionOrder(
            order_id=f"SHOT-ORDER-{i+1:03d}", user_id=u.id, plan_id=plan.id,
            item_name="Global 国际版", amount=Decimal("1.20"),
            payment_method="shot", status="paid",
            paid_at=T0 + timedelta(days=1), created_at=T0 + timedelta(days=1),
        ))
    db.flush()

    # ---- 邀请码：共 128 张；active 96；uses 合计 9 ----
    codes = []

    def add_code(code, user_id, max_uses, use_count, expires_at, is_active=True,
                 whitelist="", batch_id=None, batch_name=None):
        c = models.InvitationCode(
            code=code, user_id=user_id, batch_id=batch_id, batch_name=batch_name,
            max_uses=max_uses, use_count=use_count, expires_at=expires_at,
            is_active=is_active, whitelist=whitelist, created_at=T_CODE,
        )
        codes.append(c)
        return c

    # 30 张已过期（xiaye）
    for i in range(30):
        add_code(f"INV-2026-{1000+i:04d}", xiaye.id, 5, 0, T_EXPIRED)
    # 87 张可用通用码（xiaye）
    for i in range(87):
        add_code(f"INV-2026-{2000+i:04d}", xiaye.id, 5, 0, T_EXP)
    # 「十一月邀请批」10 张（xiaye，use 合计 8：3/5、5/5、其余 0）
    batch_uses = [3, 5, 0, 0, 0, 0, 0, 0, 0, 0]
    batch_codes = []
    for i, uc in enumerate(batch_uses):
        batch_codes.append(add_code(
            f"INV-2026-{3000+i:04d}", xiaye.id, 5, uc, T_EXP,
            batch_id="b01-nov-batch", batch_name="十一月邀请批"))
    # sssvip 的 1 张已停用码（不限次数、已用 1 次、白名单 sssvip、永久）
    # 注意：max_uses 传 None 会被模型 default=100 吞掉（实测），不限次数须用 0，
    # 这里先按 0 落库，DTO 即按「不限」显示。
    add_code("INV-2026-4001", sssvip.id, 0, 1, None,
             is_active=False, whitelist="sssvip")
    assert len(codes) == 128, len(codes)
    db.add_all(codes)
    db.flush()

    # ---- 邀请记录：42 条（xiaye 40 条 + sssvip 2 条），9 人已付费 ----
    for i, u in enumerate(friends):
        inviter = xiaye if i < 40 else sssvip
        db.add(models.InvitationRecord(
            inviter_id=inviter.id, invitee_id=u.id,
            code_id=batch_codes[i % len(batch_codes)].id,
            reward_points=0, created_at=T0,
        ))
    db.flush()

    # ---- 返利计提：credited 合计 12.50；pending 合计 3.20（2 笔）----
    accruals = [
        # (invitee, paid, rebate, status)
        (friends[0], "150.00", "7.50", "credited"),
        (friends[1], "100.00", "5.00", "credited"),
        (friends[2], "40.00", "2.00", "pending"),
        (friends[3], "24.00", "1.20", "pending"),
    ]
    for j, (u, paid, rebate, status) in enumerate(accruals):
        db.add(models.InviteRebateAccrual(
            inviter_id=xiaye.id, invitee_id=u.id,
            source="subscription_order", source_ref=f"SHOT-ORDER-{j+1:03d}",
            paid_amount=Decimal(paid), rebate_amount=Decimal(rebate),
            percent=5, status=status, created_at=T0 + timedelta(days=1),
            credited_at=(T0 + timedelta(days=1)) if status == "credited" else None,
        ))

    # 默认服：生产上它被改名为「主服」，这里直接按生产的名字种，
    # 免得截图顶栏与生产不一致；后端启动时见 slug='main' 已存在即跳过自建。
    db.add(models.ServerRealm(name="主服", slug="main", url="",
                              description="", is_active=True, sort_order=0))
    db.commit()

    # 自检：接口口径反推
    from sqlalchemy import func as _func
    relations = db.query(models.InvitationRecord).count()
    paid = (db.query(models.InvitationRecord.invitee_id).distinct()
            .join(models.SubscriptionOrder,
                  models.SubscriptionOrder.user_id
                  == models.InvitationRecord.invitee_id)
            .filter(models.SubscriptionOrder.status == "paid").count())
    credited = db.query(models.InviteRebateAccrual).filter_by(status="credited").all()
    pending = db.query(models.InviteRebateAccrual).filter_by(status="pending").all()
    _uses = db.query(_func.coalesce(_func.sum(models.InvitationCode.use_count), 0)).scalar()
    print(f"relations={relations} paid={paid} "
          f"conversion={paid/relations:.4f} -> {paid/relations*100:.1f}%")
    print(f"credited={sum(Decimal(str(r.rebate_amount)) for r in credited):.2f} "
          f"pending={sum(Decimal(str(r.rebate_amount)) for r in pending):.2f} "
          f"pending_count={len(pending)}")
    print(f"codes={db.query(models.InvitationCode).count()} "
          f"active={db.query(models.InvitationCode).filter_by(is_active=True).count()} "
          f"uses={int(_uses)}")
finally:
    db.close()
print("SEED OK:", DB_PATH)
