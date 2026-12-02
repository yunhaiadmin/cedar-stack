# -*- coding: utf-8 -*-
"""Go 业务面灰度接线·求片分面（迁移第 6 步灰度接线 G8 第三片）。

范围＝business-spec S3（求片/追剧/外部服务 MP 对接面）在 Go biz
路由表里的 44 条，逐个在 cedar handler 顶部（鉴权依赖之后）接
``go_biz.maybe_forward_biz(..., face="seek")``：

- 用户端求片 14（api/user.py：media-seek 一组）；
- 管理端求片 7（api/admin.py）＋缺集管理 4
  （api/admin_missing_episodes.py）；
- 想看商店 4（api/store_requests.py，用户/管理各半）；
- 外部服务管理 15（api/servers.py，含 MP/qB 的增删改测与
  ops 面——MP 对接面在 Go 侧同属 seek，分面键一个）。

钉死口径：
- 开关全关时 44 个落点零行为变化（本地组装逐字不变）；
- 分面硬门在 seek 落点复验：总开关＋比例 100＋白名单齐备
  但 seek 面键未启用 → 仍走本地；
- 开面后命中端点走 Go；非 seek 面端点（account 面的
  /api/user/auth/me、notify 面的 /api/user/messages）不被
  seek 面顺手捞走；
- 写面三态在 seek 写端点（POST /api/user/media-seek/{id}/
  supplement）上钉死：Go 5xx → 502 不回落不落本地副作用；
  连接失败（未派发）→ 回落本地组装；Go 200 → 原样透传且
  请求体逐字节转交。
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


def _seek_all_on(db):
    _set(db, go_biz_enabled="true", go_biz_seek_enabled="true",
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
    from backend.api import (admin_missing_episodes, emby_portal,
                             servers, store_requests)
    from backend.api import user as user_api
    from backend.api.admin_core import admin_router, get_current_admin
    from backend.api.emby_portal import get_current_user_jwt
    from backend.api.user import get_current_user
    from backend.database import get_db

    app = FastAPI()
    app.include_router(emby_portal.auth_router)
    app.include_router(user_api.user_router)
    app.include_router(admin_router)
    app.include_router(store_requests.router)
    app.include_router(store_requests.admin_router)
    app.include_router(servers.router)
    app.include_router(admin_missing_episodes.missing_router)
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


def _seed_request(db, user_id, status="pending"):
    row = models.MovieRequest(user_id=user_id, movie_name="测试片",
                              status=status)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


# ---------------------------------------------------------------------------
# 开关关：本地组装逐字不变
# ---------------------------------------------------------------------------

def test_seek_wiring_off_is_local(ctx):
    client = ctx["client"]
    db = ctx["db"]

    resp = client.get("/api/user/media-seek")
    assert resp.status_code == 200
    assert resp.json()["requests"] == []

    resp = client.get("/api/user/media-seek/hot")
    assert resp.status_code == 200
    assert resp.json() == {"requests": []}

    resp = client.get("/api/admin/media-seek")
    assert resp.status_code == 200
    assert resp.json() == []

    resp = client.get("/api/admin/servers/summary")
    assert resp.status_code == 200

    resp = client.get("/api/admin/missing-episodes/summary")
    assert resp.status_code == 200

    # 写端点本地组装：撤回自己的待审求片 → 状态落 withdrawn。
    row = _seed_request(db, ctx["user"].id)
    resp = client.delete(f"/api/user/media-seek/{row.id}")
    assert resp.status_code == 200
    db.refresh(row)
    assert row.status == "withdrawn"

    # 想看商店总闸（STORE_ENABLED）默认关：惰性 404 是既有本地
    # 行为，接线后逐字不变（且不许有任何转发尝试，见硬门用例）。
    resp = client.get("/api/user/store/requests")
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# 分面硬门：面键未启用时白名单＋比例齐备也不放行
# ---------------------------------------------------------------------------

def test_seek_face_hard_gate_at_wiring(ctx, monkeypatch):
    _set(ctx["db"], go_biz_enabled="true", go_biz_percent="100",
         go_biz_allowlist_users=(
             f"{ctx['user'].id},{ctx['admin'].id}"))
    # 注意：没开 go_biz_seek_enabled。
    monkeypatch.setattr(
        gb, "forward_biz",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("面未启用不许转发")))
    resp = ctx["client"].get("/api/user/media-seek")
    assert resp.status_code == 200
    assert resp.json()["requests"] == []
    resp = ctx["client"].get("/api/admin/media-seek")
    assert resp.status_code == 200
    assert resp.json() == []
    resp = ctx["client"].get("/api/admin/servers/summary")
    assert resp.status_code == 200


# ---------------------------------------------------------------------------
# 开面：44 个命中端点走 Go，非 seek 面不误伤
# ---------------------------------------------------------------------------

def test_seek_wiring_on_goes_go(ctx, monkeypatch):
    from starlette.responses import JSONResponse

    _seek_all_on(ctx["db"])
    monkeypatch.setattr(
        gb, "forward_biz",
        lambda *a, **k: JSONResponse({"go": True}, status_code=200))
    monkeypatch.setenv("STORE_ENABLED", "1")
    client = ctx["client"]
    uid = ctx["user"].id

    seek_gets = [
        "/api/user/media-seek/search?query=x",
        "/api/user/media-seek/seasons?tmdb_id=1",
        "/api/user/media-seek/lookup?name=x",
        "/api/user/media-seek/missing?tmdb_id=1",
        "/api/user/media-seek/hot",
        "/api/user/media-seek/plaza",
        "/api/user/media-seek/work?tmdb_id=1",
        "/api/user/media-seek",
        "/api/admin/media-seek",
        f"/api/admin/media-seek/user-quota/{uid}",
        "/api/user/store/requests",
        "/api/user/store/requests/board",
        "/api/admin/store/requests",
        "/api/admin/servers",
        "/api/admin/servers/overview",
        "/api/admin/servers/summary",
        "/api/admin/servers/1/rclone-conf",
        "/api/admin/servers/1/ops",
        "/api/admin/missing-episodes",
        "/api/admin/missing-episodes/summary",
        "/api/admin/missing-episodes/fill-config",
    ]
    for path in seek_gets:
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert resp.json() == {"go": True}, path

    server_payload = {"name": "mp", "kind": "moviepilot",
                      "url": "http://mp:3000"}
    seek_writes = [
        ("POST", "/api/user/media-seek/missing-request",
         {"tmdb_id": "1"}),
        ("POST", "/api/user/media-seek/chase",
         {"tmdb_id": "1", "note": "追"}),
        ("POST", "/api/user/media-seek", {"movie_name": "测试片"}),
        ("DELETE", "/api/user/media-seek/123", None),
        ("POST", "/api/user/media-seek/123/supplement",
         {"body": "补充"}),
        ("POST", "/api/user/media-seek/123/vote", None),
        ("POST", "/api/admin/media-seek/123/push", {}),
        ("PUT", "/api/admin/media-seek/123", {"status": "approved"}),
        ("POST", "/api/admin/media-seek/batch-approve", {"ids": [1]}),
        ("POST", "/api/admin/media-seek/approve-all-pending", {}),
        ("POST", "/api/admin/media-seek/123/mark-in-library", {}),
        ("POST", "/api/user/store/requests", {"tmdb_id": "1"}),
        ("POST", "/api/admin/servers", server_payload),
        ("PUT", "/api/admin/servers/1", server_payload),
        ("POST", "/api/admin/servers/test",
         {"kind": "moviepilot", "url": "http://mp:3000"}),
        ("POST", "/api/admin/servers/1/test", None),
        ("POST", "/api/admin/servers/1/activate", None),
        ("POST", "/api/admin/servers/1/toggle", None),
        ("DELETE", "/api/admin/servers/1", None),
        ("POST", "/api/admin/servers/1/rclone-conf", {"conf": "x"}),
        ("POST", "/api/admin/servers/mounts/health", None),
        ("POST", "/api/admin/servers/1/ops/scan", {}),
        ("PUT", "/api/admin/missing-episodes/fill-config", {}),
    ]
    for method, path, payload in seek_writes:
        resp = client.request(method, path, json=payload)
        assert resp.status_code == 200, path
        assert resp.json() == {"go": True}, path

    # 非 seek 面：只开 seek 时不许被捞走（本地组装）。
    resp = client.get("/api/user/auth/me")
    assert resp.status_code == 200
    assert resp.json() != {"go": True}
    resp = client.get("/api/user/messages")
    assert resp.status_code == 200
    assert resp.json() != {"go": True}


# ---------------------------------------------------------------------------
# 写面三态在 seek 写端点上（真转发路径，MockTransport）
# ---------------------------------------------------------------------------

def _mock_go(ctx, monkeypatch, handler):
    _seek_all_on(ctx["db"])
    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(gb, "_get_client", lambda: client)


def test_seek_write_go_5xx_is_502_no_local_side_effect(ctx, monkeypatch):
    row = _seed_request(ctx["db"], ctx["user"].id)
    _mock_go(ctx, monkeypatch,
             lambda r: httpx.Response(500, content=b"boom"))
    resp = ctx["client"].post(
        f"/api/user/media-seek/{row.id}/supplement",
        json={"body": "note-1"})
    assert resp.status_code == 502
    assert resp.json() == {"detail": "Bad Gateway"}
    # 已派发结果未知：不回落本地——补充说明不许落行。
    assert ctx["db"].query(models.MovieRequestSupplement).count() == 0


def test_seek_write_connect_error_falls_back_local(ctx, monkeypatch):
    row = _seed_request(ctx["db"], ctx["user"].id)

    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    _mock_go(ctx, monkeypatch, handler)
    resp = ctx["client"].post(
        f"/api/user/media-seek/{row.id}/supplement",
        json={"body": "note-1"})
    assert resp.status_code == 200
    assert resp.json()["success"] is True
    # 未派发回落本地组装：补充说明已落行。
    assert ctx["db"].query(models.MovieRequestSupplement).count() == 1


def test_seek_write_go_200_passthrough(ctx, monkeypatch):
    row = _seed_request(ctx["db"], ctx["user"].id)
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["body"] = request.content
        return httpx.Response(200, json={"go": True},
                              headers={"Content-Type": "application/json"})

    _mock_go(ctx, monkeypatch, handler)
    resp = ctx["client"].post(
        f"/api/user/media-seek/{row.id}/supplement",
        json={"body": "note-1"})
    assert resp.status_code == 200
    assert resp.json() == {"go": True}
    # 请求体逐字节转交（FastAPI 解析体已缓存）。
    assert seen["path"] == f"/api/user/media-seek/{row.id}/supplement"
    assert seen["body"] == b'{"body":"note-1"}'
    assert ctx["db"].query(models.MovieRequestSupplement).count() == 0


def test_seek_read_go_5xx_falls_back_local(ctx, monkeypatch):
    _mock_go(ctx, monkeypatch,
             lambda r: httpx.Response(500, content=b"boom"))
    resp = ctx["client"].get("/api/user/media-seek")
    # 读面 5xx 是头出前失败：回落本地组装，不回 502。
    assert resp.status_code == 200
    assert resp.json()["requests"] == []
