# -*- coding: utf-8 -*-
"""Go 业务面灰度接线·账号分面（迁移第 6 步灰度接线 G8 第二片）。

范围＝business-spec S2（A1–A10＋G1/G2/G10）在 Go biz 路由表里
的 63 条，其中 50 条在 handler 入口有已鉴权用户/管理员可凭——
本片逐个在 handler 顶部（鉴权依赖之后）接
``go_biz.maybe_forward_biz(..., face="account")``。其余 13 条
未登录端点（register/login/refresh/找回密码/admin login/
magic 交换等）在入口无用户、通用族按 user_id 分桶无从判定，
不接（留 Python，见 PR 报告）；G1 一起看是 WS 长连，不走
HTTP 网关。

钉死口径：
- 开关全关时 50 个落点零行为变化（本地组装逐字不变）；
- 分面硬门在 account 落点复验：总开关＋比例 100＋白名单齐备
  但 account 面键未启用 → 仍走本地；
- 开面后命中端点走 Go、未命中留 Python；非 account 面端点
  （messages=notify、media-seek=seek）不被 account 面顺手捞走；
- 写面三态在 account 写端点（POST /api/user/security/totp/setup）
  上钉死：Go 5xx → 502 不回落不落本地副作用；连接失败（未
  派发）→ 回落本地组装；Go 200 → 原样透传。
"""
import os
import types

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


def _account_all_on(db, user_id=None):
    values = {"go_biz_enabled": "true", "go_biz_account_enabled": "true",
              "go_biz_percent": "100"}
    if user_id is not None:
        values["go_biz_allowlist_users"] = str(user_id)
    _set(db, **values)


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

    from backend.api import (account_security, admin_login_lockout,
                             admin_user_grants, admins_admin, emby_portal,
                             play_status, player_prefs, sub_accounts,
                             tg_bind)
    from backend.api import user as user_api
    from backend.api.admin_core import admin_router, get_current_admin
    from backend.api.emby_portal import get_current_user_jwt
    from backend.api.user import get_current_user
    from backend.database import get_db

    app = FastAPI()
    app.include_router(emby_portal.auth_router)
    app.include_router(user_api.user_router)
    app.include_router(account_security.security_router)
    app.include_router(account_security.platform_router)
    app.include_router(sub_accounts.sub_accounts_router)
    app.include_router(tg_bind.router)
    app.include_router(player_prefs.router)
    app.include_router(play_status.router)
    app.include_router(admin_router)  # admin_auth/admin_magic/grants
    app.include_router(admins_admin.router)
    app.include_router(admin_login_lockout.admin_login_lockout_router)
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


# ---------------------------------------------------------------------------
# 开关关：本地组装逐字不变
# ---------------------------------------------------------------------------

def test_account_wiring_off_is_local(ctx):
    client = ctx["client"]
    resp = client.get("/api/user/auth/me")
    assert resp.status_code == 200
    assert resp.json()["username"] == "alice"

    resp = client.get("/api/user/security/api-keys")
    assert resp.status_code == 200
    assert resp.json() == {"items": []}

    resp = client.get("/api/user/telegram/status")
    assert resp.status_code == 200
    assert resp.json()["bound"] is False

    resp = client.get("/api/user/player-preferences")
    assert resp.status_code == 200
    assert "preferences" in resp.json()

    resp = client.get("/api/admin/auth/me")
    assert resp.status_code == 200
    assert resp.json()["username"] == "root"

    # 写端点本地组装：logout bump token_version 并落库。
    before = ctx["user"].token_version or 0
    resp = client.post("/api/user/auth/logout")
    assert resp.status_code == 200
    ctx["db"].refresh(ctx["user"])
    assert (ctx["user"].token_version or 0) == before + 1


# ---------------------------------------------------------------------------
# 分面硬门：面键未启用时白名单＋比例齐备也不放行
# ---------------------------------------------------------------------------

def test_account_face_hard_gate_at_wiring(ctx, monkeypatch):
    _set(ctx["db"], go_biz_enabled="true", go_biz_percent="100",
         go_biz_allowlist_users=str(ctx["user"].id))
    # 注意：没开 go_biz_account_enabled。
    monkeypatch.setattr(
        gb, "forward_biz",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("面未启用不许转发")))
    resp = ctx["client"].get("/api/user/auth/me")
    assert resp.status_code == 200
    assert resp.json()["username"] == "alice"
    resp = ctx["client"].get("/api/user/security/api-keys")
    assert resp.status_code == 200
    assert resp.json() == {"items": []}


# ---------------------------------------------------------------------------
# 开面：命中端点走 Go，非 account 面不误伤
# ---------------------------------------------------------------------------

def test_account_wiring_on_goes_go(ctx, monkeypatch):
    from starlette.responses import JSONResponse

    _account_all_on(ctx["db"])
    monkeypatch.setattr(
        gb, "forward_biz",
        lambda *a, **k: JSONResponse({"go": True}, status_code=200))
    client = ctx["client"]
    uid = ctx["user"].id

    account_gets = [
        "/api/user/auth/me",
        "/api/user/auth/login-history",
        "/api/user/security/overview",
        "/api/user/security/api-keys",
        "/api/user/security/sessions",
        "/api/user/sub-accounts",
        "/api/user/telegram/status",
        "/api/user/emby/devices",
        "/api/user/emby/stream-ranges?item_id=x&exp=1&sign=y",
        "/api/user/network-info",
        "/api/user/player-preferences",
        "/api/play/items/whatever/status",
        "/api/admin/auth/me",
        "/api/admin/admins",
        "/api/admin/auth/magic-link",
        "/api/admin/login-lockout/config",
        f"/api/admin/user-grants/{uid}",
    ]
    for path in account_gets:
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert resp.json() == {"go": True}, path

    account_writes = [
        ("POST", "/api/user/auth/logout", None),
        ("POST", "/api/user/auth/admin-handoff", None),
        ("POST", "/api/user/security/totp/setup", None),
        ("POST", "/api/user/telegram/bind-code", None),
        ("PUT", "/api/user/player-preferences", {"prefs": {}}),
        ("PUT", "/api/admin/login-lockout/config", {}),
    ]
    for method, path, payload in account_writes:
        resp = client.request(method, path, json=payload)
        assert resp.status_code == 200, path
        assert resp.json() == {"go": True}, path

    # 非 account 面：只开 account 时不许被捞走（本地组装）。
    resp = client.get("/api/user/messages")
    assert resp.status_code == 200
    assert resp.json() != {"go": True}
    resp = client.get("/api/user/media-seek")
    assert resp.status_code == 200
    assert resp.json() != {"go": True}


# ---------------------------------------------------------------------------
# 写面三态在 account 写端点上（真转发路径，MockTransport）
# ---------------------------------------------------------------------------

def _mock_go(ctx, monkeypatch, handler):
    _account_all_on(ctx["db"])
    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(gb, "_get_client", lambda: client)


def test_account_write_go_5xx_is_502_no_local_side_effect(ctx, monkeypatch):
    _mock_go(ctx, monkeypatch,
             lambda r: httpx.Response(500, content=b"boom"))
    resp = ctx["client"].post("/api/user/security/totp/setup")
    assert resp.status_code == 502
    assert resp.json() == {"detail": "Bad Gateway"}
    # 已派发结果未知：不回落本地——本地 setup 的落行不许出现。
    assert ctx["db"].query(models.UserTotp).count() == 0


def test_account_write_connect_error_falls_back_local(ctx, monkeypatch):
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    _mock_go(ctx, monkeypatch, handler)
    resp = ctx["client"].post("/api/user/security/totp/setup")
    assert resp.status_code == 200
    assert "secret" in resp.json()
    # 未派发回落本地组装：待确认 TOTP 行已落。
    assert ctx["db"].query(models.UserTotp).count() == 1


def test_account_write_go_200_passthrough(ctx, monkeypatch):
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["body"] = request.content
        return httpx.Response(200, json={"go": True},
                              headers={"Content-Type": "application/json"})

    _mock_go(ctx, monkeypatch, handler)
    resp = ctx["client"].post("/api/user/security/totp/enable",
                              json={"code": "123456"})
    assert resp.status_code == 200
    assert resp.json() == {"go": True}
    # 请求体逐字节转交（FastAPI 解析体已缓存）。
    assert seen["path"] == "/api/user/security/totp/enable"
    assert seen["body"] == b'{"code":"123456"}'
    assert ctx["db"].query(models.UserTotp).count() == 0
