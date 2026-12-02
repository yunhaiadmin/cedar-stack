# -*- coding: utf-8 -*-
"""Go 业务面灰度接线·通知分面（迁移第 6 步灰度接线 G8 第四片）。

范围＝business-spec S4（E1–E7 TG 与通知）在 Go biz 路由表里同形
的全部 HTTP 入口：仅 3 条（backend/websocket.py 的
notification_router，staff 鉴权）：

- POST /api/notifications/send（E1 通知中枢的 HTTP 发送面）；
- POST /api/notifications/broadcast（同上，频道广播）；
- GET  /api/notifications/online-users（在线列表）。

逐个在 handler 顶部（鉴权依赖之后）接
``go_biz.maybe_forward_biz(..., face="notify")``。

不在本片（对账结论，PR 报告详述）：

- GET /ws/{user_id}：WS 长连，HTTP 网关无法代理升级，不接线；
- 管理端公告 /api/admin/announcements（E4 端点本体归 S5b
  admin 面，DV-61）、POST /api/admin/users/{id}/messages
  （S5b 管理用户面）：不属 notify 分面，不接。

DV-87 接线片追加（Go 侧六条同形路由已由 aetrix-go #82 补齐
并部署，本片接线、归属 parent 裁定全归 notify 面）：

- GET  /api/user/messages（站内信列表）；
- GET  /api/user/messages/unread-count（未读数）；
- POST /api/user/messages/{id}/read（单条已读）；
- POST /api/user/messages/read-all（全部已读）；
- GET  /api/panel/notify-prefs（通知偏好读）；
- PUT  /api/panel/notify-prefs（通知偏好写）。

逐个在 handler 顶部（鉴权依赖之后）接
``go_biz.maybe_forward_biz(..., face="notify")``。

钉死口径：
- 开关全关时全部落点零行为变化（本地组装逐字不变）；
- 分面硬门在 notify 落点复验：总开关＋比例 100＋白名单齐备
  但 notify 面键未启用 → 仍走本地；
- 开面后命中端点走 Go；非 notify 面端点（account 面的
  /api/user/auth/me、seek 面的 /api/user/media-seek、plugins
  面的 /api/plugins/*）不被 notify 面顺手捞走；反之六条
  DV-87 端点只认 notify 面——其他面单开时仍走本地（归属
  钉死）；
- 写面三态在 notify 写端点（POST /api/notifications/send、
  POST /api/user/messages/read-all）上钉死：Go 5xx → 502
  不回落不落本地副作用（本地发送面不许被调用）；连接失败
  （未派发）→ 回落本地组装；Go 200 → 原样透传且请求体
  逐字节转交。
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
from backend import websocket as ws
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


def _notify_all_on(db):
    _set(db, go_biz_enabled="true", go_biz_notify_enabled="true",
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

    from backend.api import emby_portal, panel, plugin_dispatch
    from backend.api import user as user_api
    from backend.api.emby_portal import get_current_user_jwt
    from backend.api.user import get_current_user
    from backend.database import get_db

    app = FastAPI()
    app.include_router(emby_portal.auth_router)
    app.include_router(user_api.user_router)
    app.include_router(plugin_dispatch.user_router)
    app.include_router(ws.notification_router)
    app.include_router(panel.router)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_current_user_jwt] = lambda: user
    app.dependency_overrides[ws.require_staff_user] = lambda: admin
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture()
def ctx(db):
    user = _make_user(db, "alice")
    admin = _make_user(db, "root", staff=True)
    return {"db": db, "user": user, "admin": admin,
            "client": _app(db, user, admin)}


@pytest.fixture()
def sent(monkeypatch):
    """本地发送面调用记录：转发命中时不许被调用。"""
    calls = []

    async def fake_send(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(ws, "send_notification", fake_send)
    return calls


_SEND_PAYLOAD = {"user_id": 2, "title": "标题", "message": "正文",
                 "notification_type": "system.announcement"}
_BROADCAST_PAYLOAD = {"channel": "system", "title": "标题",
                      "message": "正文",
                      "notification_type": "system.announcement"}


# ---------------------------------------------------------------------------
# 开关关：本地组装逐字不变
# ---------------------------------------------------------------------------

def test_notify_wiring_off_is_local(ctx):
    client = ctx["client"]

    resp = client.post("/api/notifications/send", json=_SEND_PAYLOAD)
    assert resp.status_code == 200
    assert resp.json() == {"success": True, "message": "通知已发送"}

    resp = client.post("/api/notifications/broadcast",
                       json=_BROADCAST_PAYLOAD)
    assert resp.status_code == 200
    assert resp.json() == {"success": True, "message": "广播已发送"}

    resp = client.get("/api/notifications/online-users")
    assert resp.status_code == 200
    assert resp.json() == {"count": 0, "users": []}


# ---------------------------------------------------------------------------
# 分面硬门：面键未启用时白名单＋比例齐备也不放行
# ---------------------------------------------------------------------------

def test_notify_face_hard_gate_at_wiring(ctx, monkeypatch):
    _set(ctx["db"], go_biz_enabled="true", go_biz_percent="100",
         go_biz_allowlist_users=str(ctx["admin"].id))
    # 注意：没开 go_biz_notify_enabled。
    monkeypatch.setattr(
        gb, "forward_biz",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("面未启用不许转发")))
    resp = ctx["client"].post("/api/notifications/send",
                              json=_SEND_PAYLOAD)
    assert resp.status_code == 200
    assert resp.json() == {"success": True, "message": "通知已发送"}
    resp = ctx["client"].get("/api/notifications/online-users")
    assert resp.status_code == 200
    assert resp.json() == {"count": 0, "users": []}


# ---------------------------------------------------------------------------
# 开面：3 个命中端点走 Go，非 notify 面不误伤
# ---------------------------------------------------------------------------

def test_notify_wiring_on_goes_go(ctx, monkeypatch):
    from starlette.responses import JSONResponse

    _notify_all_on(ctx["db"])
    monkeypatch.setattr(
        gb, "forward_biz",
        lambda *a, **k: JSONResponse({"go": True}, status_code=200))
    client = ctx["client"]

    resp = client.post("/api/notifications/send", json=_SEND_PAYLOAD)
    assert resp.status_code == 200
    assert resp.json() == {"go": True}
    resp = client.post("/api/notifications/broadcast",
                       json=_BROADCAST_PAYLOAD)
    assert resp.status_code == 200
    assert resp.json() == {"go": True}
    resp = client.get("/api/notifications/online-users")
    assert resp.status_code == 200
    assert resp.json() == {"go": True}

    # 非 notify 面：只开 notify 时不许被捞走（本地组装）。
    resp = client.get("/api/user/auth/me")
    assert resp.status_code == 200
    assert resp.json() != {"go": True}
    resp = client.get("/api/user/media-seek")
    assert resp.status_code == 200
    assert resp.json() != {"go": True}
    resp = client.get("/api/plugins/whatever/ping")
    assert resp.json() != {"go": True}

    # DV-87 六条（站内信四条＋notify-prefs 两条）：notify 开面走 Go。
    resp = client.get("/api/user/messages")
    assert resp.status_code == 200
    assert resp.json() == {"go": True}
    resp = client.get("/api/user/messages/unread-count")
    assert resp.status_code == 200
    assert resp.json() == {"go": True}
    resp = client.post("/api/user/messages/1/read")
    assert resp.status_code == 200
    assert resp.json() == {"go": True}
    resp = client.post("/api/user/messages/read-all")
    assert resp.status_code == 200
    assert resp.json() == {"go": True}
    resp = client.get("/api/panel/notify-prefs")
    assert resp.status_code == 200
    assert resp.json() == {"go": True}
    resp = client.put("/api/panel/notify-prefs", json={"seek": False})
    assert resp.status_code == 200
    assert resp.json() == {"go": True}


# ---------------------------------------------------------------------------
# 写面三态在 notify 写端点上（真转发路径，MockTransport）
# ---------------------------------------------------------------------------

def _mock_go(ctx, monkeypatch, handler):
    _notify_all_on(ctx["db"])
    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(gb, "_get_client", lambda: client)


def test_notify_write_go_5xx_is_502_no_local_side_effect(
        ctx, monkeypatch, sent):
    _mock_go(ctx, monkeypatch,
             lambda r: httpx.Response(500, content=b"boom"))
    resp = ctx["client"].post("/api/notifications/send",
                              json=_SEND_PAYLOAD)
    assert resp.status_code == 502
    assert resp.json() == {"detail": "Bad Gateway"}
    # 已派发结果未知：不回落本地——本地发送面不许被调用。
    assert sent == []


def test_notify_write_connect_error_falls_back_local(
        ctx, monkeypatch, sent):
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    _mock_go(ctx, monkeypatch, handler)
    resp = ctx["client"].post("/api/notifications/send",
                              json=_SEND_PAYLOAD)
    assert resp.status_code == 200
    assert resp.json() == {"success": True, "message": "通知已发送"}
    # 未派发回落本地组装：本地发送面已按原文调用一次。
    assert len(sent) == 1
    assert sent[0]["user_id"] == _SEND_PAYLOAD["user_id"]


def test_notify_write_go_200_passthrough(ctx, monkeypatch, sent):
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["body"] = request.content
        return httpx.Response(200, json={"go": True},
                              headers={"Content-Type": "application/json"})

    _mock_go(ctx, monkeypatch, handler)
    resp = ctx["client"].post("/api/notifications/send",
                              json=_SEND_PAYLOAD)
    assert resp.status_code == 200
    assert resp.json() == {"go": True}
    # 请求体逐字节转交（FastAPI 解析体已缓存）。
    assert seen["path"] == "/api/notifications/send"
    assert seen["body"] == (
        b'{"user_id":2,"title":"\xe6\xa0\x87\xe9\xa2\x98",'
        b'"message":"\xe6\xad\xa3\xe6\x96\x87",'
        b'"notification_type":"system.announcement"}')
    assert sent == []


def test_notify_read_go_5xx_falls_back_local(ctx, monkeypatch):
    _mock_go(ctx, monkeypatch,
             lambda r: httpx.Response(500, content=b"boom"))
    resp = ctx["client"].get("/api/notifications/online-users")
    # 读面 5xx 是头出前失败：回落本地组装，不回 502。
    assert resp.status_code == 200
    assert resp.json() == {"count": 0, "users": []}


# ---------------------------------------------------------------------------
# DV-87 六条：开关关本地组装逐字不变
# ---------------------------------------------------------------------------

def test_dv87_wiring_off_is_local(ctx, sent):
    client = ctx["client"]

    resp = client.get("/api/user/messages")
    assert resp.status_code == 200
    assert resp.json() == []

    resp = client.get("/api/user/messages/unread-count")
    assert resp.status_code == 200
    assert resp.json() == {"unread_count": 0}

    resp = client.post("/api/user/messages/1/read")
    assert resp.status_code == 404
    assert resp.json() == {"detail": "消息不存在"}

    resp = client.post("/api/user/messages/read-all")
    assert resp.status_code == 200
    assert resp.json() == {"success": True, "message": "所有消息已标记为已读"}
    assert len(sent) == 1
    assert sent[0]["notification_type"] == "station.unread_count"

    resp = client.get("/api/panel/notify-prefs")
    assert resp.status_code == 200
    assert resp.json() == {"code": 0, "msg": "ok",
                           "data": {"seek": True, "expiry": True}}

    resp = client.put("/api/panel/notify-prefs", json={"seek": False})
    assert resp.status_code == 200
    assert resp.json() == {"code": 0, "msg": "ok",
                           "data": {"seek": False, "expiry": True}}


# ---------------------------------------------------------------------------
# DV-87 六条：分面硬门与归属钉死
# ---------------------------------------------------------------------------

def test_dv87_face_hard_gate_at_wiring(ctx, monkeypatch):
    _set(ctx["db"], go_biz_enabled="true", go_biz_percent="100",
         go_biz_allowlist_users=str(ctx["user"].id))
    # 注意：没开 go_biz_notify_enabled。
    monkeypatch.setattr(
        gb, "forward_biz",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("面未启用不许转发")))
    client = ctx["client"]
    resp = client.get("/api/user/messages")
    assert resp.status_code == 200
    assert resp.json() == []
    resp = client.get("/api/panel/notify-prefs")
    assert resp.status_code == 200
    assert resp.json() == {"code": 0, "msg": "ok",
                           "data": {"seek": True, "expiry": True}}


def test_dv87_other_faces_do_not_grab(ctx, monkeypatch):
    from starlette.responses import JSONResponse

    # 只开 admin＋account 面：六条的落点写死 face="notify"，
    # notify 面键不开 → 一律走本地（归属钉死）。
    _set(ctx["db"], go_biz_enabled="true", go_biz_percent="100",
         go_biz_admin_enabled="true", go_biz_account_enabled="true")
    monkeypatch.setattr(
        gb, "forward_biz",
        lambda *a, **k: JSONResponse({"go": True}, status_code=200))
    client = ctx["client"]
    resp = client.get("/api/user/messages")
    assert resp.status_code == 200
    assert resp.json() == []
    resp = client.get("/api/user/messages/unread-count")
    assert resp.status_code == 200
    assert resp.json() == {"unread_count": 0}
    resp = client.post("/api/user/messages/1/read")
    assert resp.status_code == 404
    resp = client.get("/api/panel/notify-prefs")
    assert resp.status_code == 200
    assert resp.json() == {"code": 0, "msg": "ok",
                           "data": {"seek": True, "expiry": True}}
    resp = client.put("/api/panel/notify-prefs", json={"seek": False})
    assert resp.status_code == 200
    assert resp.json() == {"code": 0, "msg": "ok",
                           "data": {"seek": False, "expiry": True}}


# ---------------------------------------------------------------------------
# DV-87 写面三态（POST /api/user/messages/read-all，真转发路径）
# ---------------------------------------------------------------------------

def test_dv87_write_go_5xx_is_502_no_local_side_effect(
        ctx, monkeypatch, sent):
    _mock_go(ctx, monkeypatch,
             lambda r: httpx.Response(500, content=b"boom"))
    resp = ctx["client"].post("/api/user/messages/read-all")
    assert resp.status_code == 502
    assert resp.json() == {"detail": "Bad Gateway"}
    # 已派发结果未知：不回落本地——未读数推送不许被调用。
    assert sent == []


def test_dv87_write_connect_error_falls_back_local(
        ctx, monkeypatch, sent):
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    _mock_go(ctx, monkeypatch, handler)
    resp = ctx["client"].post("/api/user/messages/read-all")
    assert resp.status_code == 200
    assert resp.json() == {"success": True, "message": "所有消息已标记为已读"}
    assert len(sent) == 1
    assert sent[0]["notification_type"] == "station.unread_count"
    assert sent[0]["data"] == {"unread_count": 0}


def test_dv87_write_go_200_passthrough(ctx, monkeypatch, sent):
    _mock_go(ctx, monkeypatch,
             lambda r: httpx.Response(200, json={"go": True},
                                      headers={
                                          "Content-Type":
                                              "application/json"}))
    resp = ctx["client"].post("/api/user/messages/read-all")
    assert resp.status_code == 200
    assert resp.json() == {"go": True}
    assert sent == []


def test_dv87_single_read_connect_error_falls_back_local(
        ctx, monkeypatch):
    db = ctx["db"]
    msg = models.StationMessage(
        from_user_id=None, to_user_id=ctx["user"].id,
        title="标题", content="正文", message_type="system",
        is_read=False)
    db.add(msg)
    db.commit()
    db.refresh(msg)

    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    _mock_go(ctx, monkeypatch, handler)
    resp = ctx["client"].post(f"/api/user/messages/{msg.id}/read")
    assert resp.status_code == 200
    assert resp.json() == {"success": True, "message": "消息已标记为已读"}
    db.refresh(msg)
    assert msg.is_read is True


# ---------------------------------------------------------------------------
# DV-87 读面回落（GET /api/user/messages，Go 5xx → 本地组装）
# ---------------------------------------------------------------------------

def test_dv87_read_go_5xx_falls_back_local(ctx, monkeypatch):
    _mock_go(ctx, monkeypatch,
             lambda r: httpx.Response(500, content=b"boom"))
    resp = ctx["client"].get("/api/user/messages")
    assert resp.status_code == 200
    assert resp.json() == []
    resp = ctx["client"].get("/api/user/messages/unread-count")
    assert resp.status_code == 200
    assert resp.json() == {"unread_count": 0}
