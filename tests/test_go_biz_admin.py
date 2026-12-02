# -*- coding: utf-8 -*-
"""Go 业务面灰度接线·管理分面（迁移第 6 步灰度接线 G8 第五片）。

范围＝business-spec S5a＋S5b 在 Go biz 路由表里的 273 条（admin
分面），逐个在 cedar handler 顶部（鉴权依赖之后）接
``go_biz.maybe_forward_biz(..., face="admin")``，其中：

- 256 条落点接线（47 个文件，含 D3 插件管理 CRUD 10 条——
  admin_plugins.py 管理侧，plugins 片当时只接了分发面）；
- 5 条 registration-codes 写口在 CAPTURE_TABLE 账本族里，框架
  写死只查账本族、永不落通用族，本片不碰；
- GET /ws/{user_id} 是 WebSocket 不是 HTTP 面，不接；
- /api/notifications/* 三条已由 notify 面（#612）接线，不重复接；
- 17 条真公开端点（site 10＋danmu 公开面 4＋setup 2＋首页板块
  顺序读 1）无登录用户、框架按 user_id 分桶恒不转发，不接死代码；
- A9 GET /api/admin/user-grants/{user_id} 已由 account 面
  （#609）接线，本片不重复接、只钉归属（见末尾用例）。

钉死口径：
- 开关全关时落点零行为变化（本地组装逐字不变）；
- 分面硬门在 admin 落点复验：总开关＋比例 100＋白名单齐备
  但 admin 面键未启用 → 仍走本地；
- 开面后抽样端点（含 D3 插件管理）走 Go；其余面端点
  （account 的 /api/user/auth/me、seek 的 /api/user/media-seek、
  account 的 A9 user-grants）不被 admin 面顺手捞走；
- 写面三态在 admin 写端点（POST /api/admin/announcements）上
  钉死：Go 5xx → 502 不回落不落本地副作用；连接失败（未派发）
  → 回落本地组装；Go 200 → 原样透传且请求体逐字节转交；
- 读面 5xx 头出前回落本地（GET /api/admin/announcements）。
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


def _admin_all_on(db):
    _set(db, go_biz_enabled="true", go_biz_admin_enabled="true",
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

    from backend.api import admin as admin_api  # noqa: F401（注册路由）
    from backend.api import (admin_plugins, admin_user_grants,
                             emby_portal, emby_servers, realms)
    from backend.api import user as user_api
    from backend.api.admin_core import admin_router, get_current_admin
    from backend.api.emby_portal import get_current_user_jwt
    from backend.api.user import get_current_user
    from backend.database import get_db

    app = FastAPI()
    app.include_router(emby_portal.auth_router)
    app.include_router(user_api.user_router)
    app.include_router(admin_router)  # announcements / user-grants
    app.include_router(admin_plugins.router)
    app.include_router(emby_servers.router)
    app.include_router(realms.router)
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

def test_admin_wiring_off_is_local(ctx):
    client = ctx["client"]
    db = ctx["db"]

    resp = client.get("/api/admin/announcements")
    assert resp.status_code == 200
    assert resp.json() == []

    # D3 插件管理（读＋写）本地组装。
    resp = client.get("/api/admin/plugins")
    assert resp.status_code == 200
    assert resp.json() == {"plugins": []}

    resp = client.post("/api/admin/announcements",
                       json={"title": "标题", "content": "正文"})
    assert resp.status_code == 200
    assert resp.json()["success"] is True
    assert db.query(models.Announcement).count() == 1

    # A9 读面本地组装（account 面接线在开关关时同样零变化）。
    resp = client.get(f"/api/admin/user-grants/{ctx['user'].id}")
    assert resp.status_code == 200
    assert resp.json() != {"go": True}


# ---------------------------------------------------------------------------
# 分面硬门：面键未启用时白名单＋比例齐备也不放行
# ---------------------------------------------------------------------------

def test_admin_face_hard_gate_at_wiring(ctx, monkeypatch):
    _set(ctx["db"], go_biz_enabled="true", go_biz_percent="100",
         go_biz_allowlist_users=(
             f"{ctx['user'].id},{ctx['admin'].id}"))
    # 注意：没开 go_biz_admin_enabled。
    monkeypatch.setattr(
        gb, "forward_biz",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("面未启用不许转发")))
    resp = ctx["client"].get("/api/admin/announcements")
    assert resp.status_code == 200
    assert resp.json() == []
    resp = ctx["client"].get("/api/admin/plugins")
    assert resp.status_code == 200
    assert resp.json() == {"plugins": []}
    resp = ctx["client"].get("/api/admin/emby/servers")
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# 开面：抽样端点走 Go（含 D3），其余面端点不误伤
# ---------------------------------------------------------------------------

def test_admin_wiring_on_goes_go(ctx, monkeypatch):
    from starlette.responses import JSONResponse

    _admin_all_on(ctx["db"])
    monkeypatch.setattr(
        gb, "forward_biz",
        lambda *a, **k: JSONResponse({"go": True}, status_code=200))
    client = ctx["client"]

    admin_gets = [
        "/api/admin/announcements",
        "/api/admin/plugins",                    # D3 插件管理列表
        "/api/admin/plugins/demo",               # D3 插件详情
        "/api/admin/plugins/demo/purge-preview",  # D3 清理预览
        "/api/admin/emby/servers",
        "/api/admin/realms",
        "/api/admin/realms/overview",
    ]
    for path in admin_gets:
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert resp.json() == {"go": True}, path

    admin_writes = [
        ("POST", "/api/admin/announcements",
         {"title": "t", "content": "c"}),
        ("POST", "/api/admin/plugins/demo/enable", None),   # D3 写
        ("POST", "/api/admin/plugins/demo/disable", None),  # D3 写
        ("PUT", "/api/admin/emby/server-name", {"name": "x"}),
    ]
    for method, path, payload in admin_writes:
        resp = client.request(method, path, json=payload)
        assert resp.status_code == 200, path
        assert resp.json() == {"go": True}, path

    # 非 admin 面：只开 admin 时不许被捞走（本地组装）。
    resp = client.get("/api/user/auth/me")       # account 面
    assert resp.status_code == 200
    assert resp.json() != {"go": True}
    resp = client.get("/api/user/media-seek")    # seek 面
    assert resp.status_code == 200
    assert resp.json() != {"go": True}
    # A9 user-grants 归 account 面：admin 面开、account 面关 → 本地。
    resp = client.get(f"/api/admin/user-grants/{ctx['user'].id}")
    assert resp.status_code == 200
    assert resp.json() != {"go": True}


def test_a9_user_grants_belongs_to_account_face(ctx, monkeypatch):
    """A9 的分面归属是 account（#609 已接）：admin＋account 同开
    时它走 Go——走的是 account 面键，不是被 admin 面顺手捞走
    （上一用例已钉 admin 单开时它留本地）。"""
    from starlette.responses import JSONResponse

    _set(ctx["db"], go_biz_enabled="true", go_biz_admin_enabled="true",
         go_biz_account_enabled="true", go_biz_percent="100")
    monkeypatch.setattr(
        gb, "forward_biz",
        lambda *a, **k: JSONResponse({"go": True}, status_code=200))
    resp = ctx["client"].get(
        f"/api/admin/user-grants/{ctx['user'].id}")
    assert resp.status_code == 200
    assert resp.json() == {"go": True}


# ---------------------------------------------------------------------------
# 写面三态在 admin 写端点上（真转发路径，MockTransport）
# ---------------------------------------------------------------------------

def _mock_go(ctx, monkeypatch, handler):
    _admin_all_on(ctx["db"])
    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(gb, "_get_client", lambda: client)


def test_admin_write_go_5xx_is_502_no_local_side_effect(ctx, monkeypatch):
    _mock_go(ctx, monkeypatch,
             lambda r: httpx.Response(500, content=b"boom"))
    resp = ctx["client"].post(
        "/api/admin/announcements", json={"title": "t", "content": "c"})
    assert resp.status_code == 502
    assert resp.json() == {"detail": "Bad Gateway"}
    # 已派发结果未知：不回落本地——公告不许落行。
    assert ctx["db"].query(models.Announcement).count() == 0


def test_admin_write_connect_error_falls_back_local(ctx, monkeypatch):
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    _mock_go(ctx, monkeypatch, handler)
    resp = ctx["client"].post(
        "/api/admin/announcements", json={"title": "t", "content": "c"})
    assert resp.status_code == 200
    assert resp.json()["success"] is True
    # 未派发回落本地组装：公告已落行。
    assert ctx["db"].query(models.Announcement).count() == 1


def test_admin_write_go_200_passthrough(ctx, monkeypatch):
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["body"] = request.content
        return httpx.Response(200, json={"go": True},
                              headers={"Content-Type": "application/json"})

    _mock_go(ctx, monkeypatch, handler)
    resp = ctx["client"].post(
        "/api/admin/announcements", json={"title": "t", "content": "c"})
    assert resp.status_code == 200
    assert resp.json() == {"go": True}
    # 请求体逐字节转交（FastAPI 解析体已缓存）。
    assert seen["path"] == "/api/admin/announcements"
    assert seen["body"] == b'{"title":"t","content":"c"}'
    assert ctx["db"].query(models.Announcement).count() == 0


def test_admin_read_go_5xx_falls_back_local(ctx, monkeypatch):
    _mock_go(ctx, monkeypatch,
             lambda r: httpx.Response(500, content=b"boom"))
    resp = ctx["client"].get("/api/admin/announcements")
    # 读面 5xx 是头出前失败：回落本地组装，不回 502。
    assert resp.status_code == 200
    assert resp.json() == []
