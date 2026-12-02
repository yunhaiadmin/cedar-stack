# -*- coding: utf-8 -*-
"""Go 业务面灰度接线·经济分面（迁移第 6 步灰度接线 G8 第六片）。

范围＝business-spec S6（经济读面＋配置写面）＋S7 中不在账本捕获表
（CAPTURE_TABLE 50 条）里的路由，共 90 条落点接
``go_biz.maybe_forward_biz(..., face="econ")``，逐条对账表见
goals/aetrix-go/hidden_files/g8-econ-reconcile.md。其中：

- CAPTURE_TABLE 的 45 条（S6/S7 块内）不接：框架判定序写死，
  捕获路径只查账本族（go_ledger_*）、永不落通用族，本片用例钉死
  「econ 面全开时账本路径仍恒留 Python」；
- 6 条无鉴权用户端点（payment/methods、payment/plans、
  coupon/config、invite/config、subscription-plans、
  payment/return）不接：框架按 user_id 分桶、user=None 恒不
  转发，接了是死代码（与 account/admin 片同口径）；
- quota-dashboard（GET /api/admin/quota-dashboard）正常接线：
  DV-80 已修（aetrix-go PR #80），不做特殊排除。

钉死口径：
- 开关全关时落点零行为变化（本地组装逐字不变）；
- 分面硬门：总开关＋比例 100＋白名单齐备但 econ 面键未启用
  → 仍走本地；
- 开面后抽样读/写端点走 Go；其余面端点（account 的
  /api/user/auth/me、admin 的 /api/admin/announcements）
  不被 econ 面顺手捞走；
- 账本路径在 econ 面全开时仍恒留 Python（判定序钉死）；
- 写面三态在非账本 econ 写端点（POST
  /api/user/economy/payment/coupon/quote）上钉死：Go 5xx →
  502 不回落；连接失败（未派发）→ 回落本地；Go 200 → 原样
  透传且请求体逐字节转交。
"""
import os

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend import config_service
from backend import go_biz as gb
from backend import models
from backend.integrations import store


@pytest.fixture()
def db_factory():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False},
        poolclass=StaticPool)
    models.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


@pytest.fixture()
def db(db_factory):
    session = db_factory()
    store.invalidate()
    yield session
    session.close()
    store.invalidate()


def _set(db, **values):
    config_service.save_config(db, values, schema="go_biz",
                               descriptions=gb.BIZ_DESCRIPTIONS)
    db.commit()
    store.invalidate()


def _econ_all_on(db):
    _set(db, go_biz_enabled="true", go_biz_econ_enabled="true",
         go_biz_percent="100")


def _make_user(db, username="alice", staff=False):
    user = models.WebUser(username=username, password_hash="x",
                          is_staff=staff, is_active=True)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def _app(db, user, admin):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api import (admin as admin_api,  # noqa: F401 注册路由
                             admin_economy,  # noqa: F401
                             admin_invitation, admin_series_follows,
                             admin_teams,  # noqa: F401
                             admin_wallet,  # noqa: F401
                             agent_center, agents_admin, coupons_admin,
                             economy, invitation, orders_admin,
                             reminders_admin, series_follow_api, teams,
                             traffic, wallet, welfare_admin)  # noqa: F401
    from backend.api import emby_portal
    from backend.api import user as user_api
    from backend.api.admin_core import admin_router, get_current_admin
    from backend.api.emby_portal import get_current_user_jwt
    from backend.api.user import get_current_user
    from backend.database import get_db

    app = FastAPI()
    app.include_router(emby_portal.auth_router)
    app.include_router(economy.router)
    app.include_router(wallet.wallet_router)
    app.include_router(invitation.router)
    app.include_router(agent_center.agent_center_router)
    app.include_router(teams.teams_router)
    app.include_router(traffic.traffic_router)
    app.include_router(user_api.user_router)
    app.include_router(series_follow_api.router)
    app.include_router(admin_router)  # admin/admin_economy/wallet/teams…
    app.include_router(coupons_admin.admin_coupons_router)
    app.include_router(orders_admin.admin_orders_router)
    app.include_router(admin_invitation.router)
    app.include_router(admin_series_follows.admin_series_follows_router)
    app.include_router(agents_admin.agents_admin_router)
    app.include_router(reminders_admin.admin_reminders_router)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_current_user_jwt] = lambda: user
    app.dependency_overrides[get_current_admin] = lambda: admin
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture()
def ctx(db):
    user = _make_user(db, "alice")
    admin = _make_user(db, "root", staff=True)
    return {"db": db, "user": user, "admin": admin,
            "client": _app(db, user, admin)}


QUOTE_BODY = {"code": "", "kind": "subscription", "item_id": 1}


# ---------------------------------------------------------------------------
# 开关关：本地组装逐字不变
# ---------------------------------------------------------------------------

def test_econ_wiring_off_is_local(ctx):
    client = ctx["client"]

    resp = client.get("/api/user/wallet")
    assert resp.status_code == 200
    assert resp.json() != {"go": True}

    resp = client.get("/api/admin/economy/settings")
    assert resp.status_code == 200
    assert "settings" in resp.json()

    resp = client.post("/api/user/economy/payment/coupon/quote",
                       json=QUOTE_BODY)
    assert resp.status_code != 502
    assert resp.json() != {"go": True}


# ---------------------------------------------------------------------------
# 分面硬门：面键未启用时白名单＋比例齐备也不放行
# ---------------------------------------------------------------------------

def test_econ_face_hard_gate_at_wiring(ctx, monkeypatch):
    _set(ctx["db"], go_biz_enabled="true", go_biz_percent="100",
         go_biz_allowlist_users=(
             f"{ctx['user'].id},{ctx['admin'].id}"))
    # 注意：没开 go_biz_econ_enabled。
    monkeypatch.setattr(
        gb, "forward_biz",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("面未启用不许转发")))
    resp = ctx["client"].get("/api/user/wallet")
    assert resp.status_code == 200
    assert resp.json() != {"go": True}
    resp = ctx["client"].get("/api/admin/economy/settings")
    assert resp.status_code == 200
    assert "settings" in resp.json()


# ---------------------------------------------------------------------------
# 开面：抽样端点走 Go，其余面端点不误伤
# ---------------------------------------------------------------------------

def test_econ_wiring_on_goes_go(ctx, monkeypatch):
    from starlette.responses import JSONResponse

    _econ_all_on(ctx["db"])
    monkeypatch.setattr(
        gb, "forward_biz",
        lambda *a, **k: JSONResponse({"go": True}, status_code=200))
    client = ctx["client"]

    econ_gets = [
        "/api/user/wallet",                       # 钱包读面
        "/api/user/wallet/ledger",
        "/api/user/economy/exchange/discount-credit",
        "/api/user/economy/payment/orders",
        "/api/user/invite/records",
        "/api/user/agent/stats",                  # 代理读面
        "/api/user/teams",                        # 团队读面
        "/api/user/subscriptions",                # S7 非账本读面
        "/api/admin/economy/settings",
        "/api/admin/economy/wallet/ledger",
        "/api/admin/economy/coupons",
        "/api/admin/quota-dashboard",             # DV-80 已修，正常接线
        "/api/admin/agents",
        "/api/admin/teams/config",
    ]
    for path in econ_gets:
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert resp.json() == {"go": True}, path

    econ_writes = [
        ("POST", "/api/user/economy/payment/coupon/quote", QUOTE_BODY),
        ("POST", "/api/user/teams/preview",
         {"line": "global", "traffic_gb": 10240, "months": 1}),
        ("PUT", "/api/admin/economy/settings", {"settings": {}}),
        ("POST", "/api/admin/economy/plans",
         {"name": "x", "price": 1.0, "duration_days": 30}),
        ("PUT", "/api/admin/invite/trial-policy", {}),
    ]
    for method, path, payload in econ_writes:
        resp = client.request(method, path, json=payload)
        assert resp.status_code == 200, path
        assert resp.json() == {"go": True}, path

    # 非 econ 面：只开 econ 时不许被捞走（本地组装）。
    resp = client.get("/api/user/auth/me")        # account 面
    assert resp.status_code == 200
    assert resp.json() != {"go": True}
    resp = client.get("/api/admin/announcements")  # admin 面
    assert resp.status_code == 200
    assert resp.json() != {"go": True}


# ---------------------------------------------------------------------------
# 账本路径在 econ 面全开时仍恒留 Python（判定序钉死）
# ---------------------------------------------------------------------------

def test_capture_paths_stay_python_with_econ_on(ctx, monkeypatch):
    from starlette.responses import JSONResponse

    _econ_all_on(ctx["db"])
    monkeypatch.setattr(
        gb, "forward_biz",
        lambda *a, **k: JSONResponse({"go": True}, status_code=200))
    client = ctx["client"]

    # HTTP 层：账本写口与账本 GET 都不许被 econ 面捞走。
    resp = client.post("/api/user/wallet/redeem", json={"code": "NOPE"})
    assert resp.json() != {"go": True}
    resp = client.get("/api/user/wallet/gift-codes")
    assert resp.json() != {"go": True}
    resp = client.post("/api/admin/economy/wallet/adjust",
                       json={"user_id": ctx["user"].id,
                             "amount_fen": 100, "reason": "t"})
    assert resp.json() != {"go": True}

    # 框架层：判定序钉死——捕获路径只查账本族，biz 全开也回
    # kind=python（账本族未开），永不落通用族 econ 判定。
    def _route(method, path):
        return gb.go_biz_route(ctx["db"], user_id=ctx["user"].id,
                               face="econ", path=path, method=method)

    for method, path in [
        ("POST", "/api/user/economy/payment/order"),
        ("POST", "/api/user/wallet/redeem"),
        ("POST", "/api/user/wallet/pay-subscription"),
        ("POST", "/api/user/teams/purchase"),
        ("POST", "/api/admin/economy/wallet/adjust"),
        ("POST", "/api/admin/economy/coupons"),
        ("GET", "/api/user/wallet/gift-codes"),
    ]:
        kind, _addr = _route(method, path)
        assert kind == "python", (method, path, kind)


# ---------------------------------------------------------------------------
# 写面三态在非账本 econ 写端点上（真转发路径，MockTransport）
# ---------------------------------------------------------------------------

def _mock_go(ctx, monkeypatch, handler):
    _econ_all_on(ctx["db"])
    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(gb, "_get_client", lambda: client)


def test_econ_write_go_5xx_is_502_no_fallback(ctx, monkeypatch):
    _mock_go(ctx, monkeypatch,
             lambda r: httpx.Response(500, content=b"boom"))
    resp = ctx["client"].post(
        "/api/user/economy/payment/coupon/quote", json=QUOTE_BODY)
    # 已派发结果未知：回 502、不回落本地试算。
    assert resp.status_code == 502
    assert resp.json() == {"detail": "Bad Gateway"}


def test_econ_write_connect_error_falls_back_local(ctx, monkeypatch):
    # 先拿开关关时的本地试算结果作基线。
    base = ctx["client"].post(
        "/api/user/economy/payment/coupon/quote", json=QUOTE_BODY)

    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    _mock_go(ctx, monkeypatch, handler)
    resp = ctx["client"].post(
        "/api/user/economy/payment/coupon/quote", json=QUOTE_BODY)
    # 未派发回落本地组装：与基线逐字一致。
    assert resp.status_code == base.status_code
    assert resp.content == base.content


def test_econ_write_go_200_passthrough(ctx, monkeypatch):
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["body"] = request.content
        return httpx.Response(200, json={"go": True},
                              headers={"Content-Type": "application/json"})

    _mock_go(ctx, monkeypatch, handler)
    resp = ctx["client"].post(
        "/api/user/economy/payment/coupon/quote", json=QUOTE_BODY)
    assert resp.status_code == 200
    assert resp.json() == {"go": True}
    # 请求体逐字节转交（FastAPI 解析体已缓存）。
    assert seen["path"] == "/api/user/economy/payment/coupon/quote"
    assert seen["body"] == b'{"code":"","kind":"subscription","item_id":1}'


def test_econ_read_go_5xx_falls_back_local(ctx, monkeypatch):
    _mock_go(ctx, monkeypatch,
             lambda r: httpx.Response(500, content=b"boom"))
    resp = ctx["client"].get("/api/user/wallet")
    # 读面 5xx 是头出前失败：回落本地组装，不回 502。
    assert resp.status_code == 200
    assert resp.json() != {"go": True}
