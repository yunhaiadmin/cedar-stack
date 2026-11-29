"""插件化批 1 专项测试：工单搬家成内置插件 aetrix.tickets。

验收口径（design-4 第三节 + 批 1 任务书）：
①启用时工单全流程可用（用户提单/列表/详情/消息/回复/关单、管理
  列表/消息/更新/回复/关单），响应形状与文案与迁移前逐项一致；
②校验口径不变（空回复 400、超长 400、已关闭回复 400、他人单 404）；
③创建/回复发 ticket.created / ticket.replied 事件；
④禁用 → 接口 404（分发断流）+ /api/site/plugins 状态可读 +
  home_summary 工单格归零；启用即恢复；
⑤卸载（墓碑）→ 同样断流、业务数据（tickets 行）保留；重装恢复；
⑥旧路径已删（core 路由模块不再有工单端点函数）。
"""
from __future__ import annotations

import pytest

from backend import models
from backend.plugins import registry

PID = "aetrix.tickets"


@pytest.fixture()
def db():
    """与批 0/一期专项同口径：用应用自身 SessionLocal 库（宿主分发、
    插件 handler 自开会话读的正是这个库）。用例后清本文件写过的行。"""
    from backend import database

    models.Base.metadata.create_all(database.engine)
    session = database.SessionLocal()
    created = {"users": [], "tickets": []}
    session.info["b1_created"] = created
    try:
        yield session
    finally:
        session.rollback()
        if created["tickets"]:
            session.query(models.TicketMessage).filter(
                models.TicketMessage.ticket_id.in_(created["tickets"])
            ).delete(synchronize_session=False)
            session.query(models.Ticket).filter(
                models.Ticket.id.in_(created["tickets"])
            ).delete(synchronize_session=False)
            session.query(models.StationMessage).filter(
                models.StationMessage.related_id.in_(created["tickets"])
            ).delete(synchronize_session=False)
        if created["users"]:
            session.query(models.WebUser).filter(
                models.WebUser.id.in_(created["users"])
            ).delete(synchronize_session=False)
        for model in (models.PluginRegistry, models.PluginKV):
            session.query(model).delete()
        session.query(models.AdminLog).filter(
            models.AdminLog.action.in_(
                ["update_ticket", "reply_ticket", "close_ticket",
                 "plugin_admin_dispatch"])
        ).delete(synchronize_session=False)
        session.commit()
        session.close()
        registry.invalidate_status_cache()


@pytest.fixture()
def host_env(db):
    from backend.plugins.builtin import BUILTIN_MANIFESTS
    from backend.plugins.host import host

    registry.invalidate_status_cache()
    host.reset_for_tests()
    yield host
    for entry in BUILTIN_MANIFESTS:
        host._clear_plugin(entry["manifest"]["id"])
    host.reset_for_tests()
    registry.invalidate_status_cache()


def _mk_user(db, username, **kw):
    user = models.WebUser(username=username, password_hash="x", **kw)
    db.add(user)
    db.commit()
    db.info["b1_created"]["users"].append(user.id)
    return user


def _client(db, host_env, user, admin):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api import plugin_dispatch
    from backend.api.admin_core import get_current_admin
    from backend.api.site import site_router
    from backend.api.user import get_current_user
    from backend.database import get_db

    host_env.bootstrap(db, start_tasks=False)
    app = FastAPI()
    app.include_router(plugin_dispatch.user_router)
    app.include_router(plugin_dispatch.admin_router)
    app.include_router(site_router)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_current_admin] = lambda: admin
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


@pytest.fixture()
def env(db, host_env):
    user = _mk_user(db, "b1fan")
    admin = _mk_user(db, "b1root", is_staff=True, admin_role="admin")
    client = _client(db, host_env, user, admin)
    return {"db": db, "host": host_env, "user": user, "admin": admin,
            "client": client}


def _create_ticket(env, title="播放卡顿", message="看剧总是缓冲"):
    resp = env["client"].post(
        f"/api/plugins/{PID}/tickets",
        json={"title": title, "category": "playback", "message": message})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    env["db"].info["b1_created"]["tickets"].append(body["ticket_id"])
    return body


# ---------------- ① 启用时全流程 ----------------

def test_user_full_flow(env):
    client = env["client"]
    body = _create_ticket(env)
    assert body["success"] is True
    assert body["message"] == "工单创建成功"
    tid = body["ticket_id"]

    resp = client.get(f"/api/plugins/{PID}/tickets")
    assert resp.status_code == 200
    rows = resp.json()["data"]
    assert len(rows) == 1
    assert rows[0]["id"] == tid and rows[0]["title"] == "播放卡顿"
    assert rows[0]["status"] == "open" and rows[0]["priority"] == "medium"
    assert rows[0]["category"] == "playback"

    resp = client.get(f"/api/plugins/{PID}/tickets?status_filter=closed")
    assert resp.json()["data"] == []

    resp = client.get(f"/api/plugins/{PID}/tickets/{tid}")
    assert resp.status_code == 200 and resp.json()["id"] == tid

    resp = client.post(f"/api/plugins/{PID}/tickets/{tid}/messages",
                       json={"message": "补充：晚上八点最明显"})
    assert resp.status_code == 200
    assert resp.json() == {"success": True, "message": "回复成功"}

    resp = client.get(f"/api/plugins/{PID}/tickets/{tid}/messages")
    msgs = resp.json()["data"]
    assert [m["message"] for m in msgs] == ["看剧总是缓冲", "补充：晚上八点最明显"]
    assert all(m["is_admin"] is False and m["admin_name"] is None
               for m in msgs)

    resp = client.post(f"/api/plugins/{PID}/tickets/{tid}/close")
    assert resp.status_code == 200
    assert resp.json() == {"success": True, "message": "工单已关闭"}
    resp = client.get(f"/api/plugins/{PID}/tickets/{tid}")
    assert resp.json()["status"] == "closed"


def test_user_validation_parity(env):
    client = env["client"]
    tid = _create_ticket(env)["ticket_id"]

    resp = client.post(f"/api/plugins/{PID}/tickets/{tid}/messages",
                       json={"message": "   "})
    assert resp.status_code == 400
    assert resp.json()["detail"] == "回复内容不能为空"

    resp = client.post(f"/api/plugins/{PID}/tickets/{tid}/messages",
                       json={"message": "x" * 2001})
    assert resp.status_code == 400
    assert resp.json()["detail"] == "回复内容过长（最多 2000 字）"

    resp = client.post(f"/api/plugins/{PID}/tickets/{tid}/close")
    assert resp.status_code == 200
    resp = client.post(f"/api/plugins/{PID}/tickets/{tid}/messages",
                       json={"message": "还有问题"})
    assert resp.status_code == 400
    assert resp.json()["detail"] == "工单已关闭，无法回复"

    resp = client.post(f"/api/plugins/{PID}/tickets",
                       json={"title": "缺正文"})
    assert resp.status_code == 422

    resp = client.get(f"/api/plugins/{PID}/tickets/99999999")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "工单不存在"


def test_user_cannot_touch_others_ticket(env):
    db, host = env["db"], env["host"]
    tid = _create_ticket(env)["ticket_id"]
    other = _mk_user(db, "b1other")
    status, payload = host.dispatch(
        db, PID, "user", "GET", f"tickets/{tid}",
        user_info={"user_id": other.id, "username": other.username})
    assert status == 404 and payload["detail"] == "工单不存在"


def test_admin_full_flow_and_audit(env):
    client, db = env["client"], env["db"]
    tid = _create_ticket(env)["ticket_id"]

    resp = client.get(f"/api/admin/plugins/{PID}/ext/tickets")
    assert resp.status_code == 200
    page = resp.json()
    assert page["total"] == 1
    row = page["tickets"][0]
    assert row["user_name"] == "b1fan"
    assert row["latest_message"] == "看剧总是缓冲"

    resp = client.post(f"/api/admin/plugins/{PID}/ext/tickets/{tid}/reply",
                       json={"message": "已定位，今晚修复"})
    assert resp.status_code == 200
    assert resp.json() == {"success": True, "message": "回复成功"}

    resp = client.get(f"/api/admin/plugins/{PID}/ext/tickets/{tid}/messages")
    msgs = resp.json()["data"]
    assert len(msgs) == 2
    assert msgs[1]["is_admin"] is True
    assert msgs[1]["admin_name"] == "b1root"

    resp = client.put(f"/api/admin/plugins/{PID}/ext/tickets/{tid}",
                      json={"priority": "high"})
    assert resp.status_code == 200
    assert resp.json() == {"success": True, "message": "工单更新成功"}

    resp = client.post(f"/api/admin/plugins/{PID}/ext/tickets/{tid}/close")
    assert resp.status_code == 200
    assert resp.json() == {"success": True, "message": "工单已关闭"}
    resp = client.post(f"/api/admin/plugins/{PID}/ext/tickets/{tid}/close")
    assert resp.status_code == 200

    db.expire_all()
    actions = {}
    for log in db.query(models.AdminLog).filter(
            models.AdminLog.target_type == "ticket").all():
        actions.setdefault(log.action, []).append(log)
    assert actions["reply_ticket"][0].details == {"closed": False}
    assert actions["update_ticket"][0].details == {"priority": "high"}
    closes = actions["close_ticket"]
    assert len(closes) == 2
    assert sorted(c.details["already_closed"] for c in closes) == [False, True]
    ticket = db.query(models.Ticket).filter(models.Ticket.id == tid).first()
    assert ticket.status == "closed" and ticket.priority == "high"


def test_pending_counts(env):
    db = env["db"]
    _create_ticket(env)
    tid2 = _create_ticket(env, title="第二张")["ticket_id"]
    env["client"].post(f"/api/plugins/{PID}/tickets/{tid2}/close")
    assert registry.pending_counts(db, PID) == {"open_tickets": 1}


# ---------------- ③ 事件 ----------------

def test_ticket_events_published(env):
    from backend.plugins.events import bus

    seen = []
    bus.subscribe(PID, "ticket.created",
                  lambda payload, ctx: seen.append(("created", payload)))
    bus.subscribe(PID, "ticket.replied",
                  lambda payload, ctx: seen.append(("replied", payload)))
    tid = _create_ticket(env)["ticket_id"]
    env["client"].post(f"/api/plugins/{PID}/tickets/{tid}/messages",
                       json={"message": "追问一句"})
    env["client"].post(f"/api/admin/plugins/{PID}/ext/tickets/{tid}/reply",
                       json={"message": "收到"})
    kinds = [k for k, _ in seen]
    assert kinds == ["created", "replied", "replied"]
    assert seen[0][1]["ticket_id"] == tid
    assert seen[1][1]["actor"] == "user"
    assert seen[2][1]["actor"] == "admin"


# ---------------- ④ 禁用断流 + G4 + home_summary ----------------

def test_disable_cutoff_and_restore(env):
    from backend.api import home_summary

    client, db, host = env["client"], env["db"], env["host"]
    tid = _create_ticket(env)["ticket_id"]
    assert len(home_summary._tickets(db, env["user"])) == 1

    registry.set_enabled(db, PID, False)
    host.apply_state(PID)

    assert client.get(f"/api/plugins/{PID}/tickets").status_code == 404
    assert client.get(
        f"/api/admin/plugins/{PID}/ext/tickets").status_code == 404
    assert home_summary._tickets(db, env["user"]) == []

    resp = client.get("/api/site/plugins")
    assert resp.status_code == 200
    state = resp.json()["plugins"][PID]
    assert state == {"enabled": False, "status": "disabled"}

    registry.set_enabled(db, PID, True)
    host.apply_state(PID)
    resp = client.get(f"/api/plugins/{PID}/tickets")
    assert resp.status_code == 200
    assert resp.json()["data"][0]["id"] == tid
    assert len(home_summary._tickets(db, env["user"])) == 1


# ---------------- ⑤ 卸载墓碑：数据保留、断流、重装恢复 ----------------

def test_uninstall_tombstone_keeps_data_and_reinstall_restores(env):
    client, db, host = env["client"], env["db"], env["host"]
    tid = _create_ticket(env)["ticket_id"]

    registry.mark_uninstalled(db, PID)
    host.apply_state(PID)

    assert client.get(f"/api/plugins/{PID}/tickets").status_code == 404
    resp = client.get("/api/site/plugins")
    assert resp.json()["plugins"][PID]["status"] == "uninstalled"
    # 业务数据保留：工单行与消息行原地不动
    db.expire_all()
    assert db.query(models.Ticket).filter(models.Ticket.id == tid).count() == 1
    assert db.query(models.TicketMessage).filter(
        models.TicketMessage.ticket_id == tid).count() == 1

    registry.reinstall(db, PID)
    host.apply_state(PID)
    resp = client.get(f"/api/plugins/{PID}/tickets")
    assert resp.status_code == 200
    assert resp.json()["data"][0]["id"] == tid


# ---------------- ⑥ 旧路径已删 ----------------

def test_old_core_endpoints_removed():
    from backend.api import admin as admin_api
    from backend.api import user as user_api

    for fn in ("get_my_tickets", "create_ticket", "get_ticket_detail",
               "get_ticket_messages", "reply_ticket", "close_ticket"):
        assert not hasattr(user_api, fn), fn
    for fn in ("get_tickets", "get_ticket_messages", "update_ticket",
               "reply_ticket", "close_ticket"):
        assert not hasattr(admin_api, fn), fn
