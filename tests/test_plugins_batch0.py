"""插件化批 0 专项测试：core_api 门面 / 生命周期补全（墓碑卸载、重装、
可选数据清理）/ 事件目录工单事件 / dispatch 无行收口。

口径来自 design-4 第四节与第五节批 0 回归清单：
①内置插件卸载后跑 bootstrap 不复活；②reinstall 后状态/出厂配置/
apply_state 恢复；③卸载默认不删业务表行、purge 按 data_scope 逐表
清且越界拒绝；④无行非内置 id 分发 404；⑤门面只转调核心现有单点。
"""
from __future__ import annotations

import pytest

from backend import models
from backend.plugins import registry


@pytest.fixture()
def db():
    """与一期专项同口径：用应用自身 SessionLocal 库（宿主/注册表的
    无参路径读的正是这个库）。用例后清掉本文件写过的行。"""
    from backend import database

    models.Base.metadata.create_all(database.engine)
    session = database.SessionLocal()
    created = {"users": [], "tickets": [], "items": [], "libraries": [],
               "events": []}
    session.info["b0_created"] = created
    try:
        yield session
    finally:
        session.rollback()
        for model in (models.PluginRegistry, models.PluginKV,
                      models.TgProactiveNotice, models.MovieRequest):
            session.query(model).delete()
        if created["tickets"]:
            session.query(models.TicketMessage).filter(
                models.TicketMessage.ticket_id.in_(created["tickets"])
            ).delete(synchronize_session=False)
            session.query(models.Ticket).filter(
                models.Ticket.id.in_(created["tickets"])
            ).delete(synchronize_session=False)
        if created["users"]:
            session.query(models.WebUser).filter(
                models.WebUser.id.in_(created["users"])
            ).delete(synchronize_session=False)
        session.query(models.AdminLog).filter(
            models.AdminLog.action.like("plugin_%")).delete(
            synchronize_session=False)
        try:
            from backend.emby_server import models as em
            if created["events"]:
                session.query(em.PlayStartEvent).filter(
                    em.PlayStartEvent.id.in_(created["events"])
                ).delete(synchronize_session=False)
            if created["items"]:
                session.query(em.MediaItem).filter(
                    em.MediaItem.id.in_(created["items"])
                ).delete(synchronize_session=False)
            if created["libraries"]:
                session.query(em.Library).filter(
                    em.Library.id.in_(created["libraries"])
                ).delete(synchronize_session=False)
        except Exception:  # noqa: BLE001 — 清理尽力而为
            session.rollback()
        session.commit()
        session.close()
        registry.invalidate_status_cache()


@pytest.fixture()
def host_env(db):
    """宿主单例隔离：用例前后清注册/订阅/任务与状态缓存（同一期口径）。"""
    from backend.plugins.builtin import BUILTIN_MANIFESTS
    from backend.plugins.host import host

    registry.invalidate_status_cache()
    host.reset_for_tests()
    yield host
    for entry in BUILTIN_MANIFESTS:
        host._clear_plugin(entry["manifest"]["id"])
    host._clear_plugin("test.demo")
    host.reset_for_tests()
    registry.invalidate_status_cache()


def _mk_user(db, username="b0fan"):
    user = models.WebUser(username=username, password_hash="x")
    db.add(user)
    db.flush()
    db.info["b0_created"]["users"].append(user.id)
    return user


# ---------------- 清单：契约版本与 data_scope ----------------

def test_core_api_version_bumped():
    from backend.plugins.manifest import CORE_API_VERSION, core_api_compatible

    assert CORE_API_VERSION == "1.1"
    # 存量 >=1.0 <2.0 声明继续兼容（纯增量）
    assert core_api_compatible(">=1.0 <2.0")
    assert core_api_compatible(">=1.1 <2.0")
    assert core_api_compatible("==1.1")
    assert not core_api_compatible("==1.0")


def test_manifest_data_scope_roundtrip():
    from backend.plugins.manifest import parse_manifest

    m = parse_manifest({
        "id": "acme.demo", "name": "Demo", "version": "1.0.0",
        "core_api": ">=1.1 <2.0",
        "data_scope": ["tickets", "ticket_messages"],
    })
    assert m.data_scope == ["tickets", "ticket_messages"]
    assert m.to_dict()["data_scope"] == ["tickets", "ticket_messages"]
    # 不声明时为空列表
    m2 = parse_manifest({
        "id": "acme.demo", "name": "Demo", "version": "1.0.0",
        "core_api": ">=1.0 <2.0"})
    assert m2.data_scope == []


@pytest.mark.parametrize("bad_scope", [
    "tickets",                 # 不是数组
    ["Bad Table"],             # 非法表名
    ["drop;table"],            # 注入形态
    [""],                      # 空名
    ["tickets", "tickets"],    # 重复
])
def test_manifest_data_scope_rejects_bad(bad_scope):
    from backend.plugins.manifest import ManifestError, parse_manifest

    with pytest.raises(ManifestError):
        parse_manifest({
            "id": "acme.demo", "name": "Demo", "version": "1.0.0",
            "core_api": ">=1.0 <2.0", "data_scope": bad_scope})


# ---------------- 事件目录：工单事件 ----------------

def test_ticket_events_in_catalog():
    from backend.plugins.events import EVENT_TYPES, EventBus

    assert "ticket.created" in EVENT_TYPES
    assert "ticket.replied" in EVENT_TYPES
    bus = EventBus()
    seen = []
    bus.subscribe("test.demo", "ticket.created",
                  lambda payload, ctx: seen.append(payload["ticket_id"]))
    assert bus.publish("ticket.created", {"ticket_id": 7}) == 1
    assert seen == [7]


# ---------------- is_enabled 无行收口 ----------------

def test_is_enabled_no_row_narrowing(db):
    # 无行：内置清单 id 仍按启用（存量兼容口径不伤本意）
    assert registry.is_enabled(db, "aetrix.proactive-notify") is True
    # 无行：非内置 id（已删行的包插件/未知 id）一律未启用
    assert registry.is_enabled(db, "acme.ghost") is False
    assert registry.is_enabled(db, "test.demo") is False


# ---------------- 生命周期：墓碑卸载 ----------------

_DEMO_ENTRY = {
    "manifest": {
        "id": "test.demo", "name": "Demo", "version": "1.0.0",
        "runtime": "inprocess", "default_enabled": True,
        "config_spec": [
            {"key": "limit", "type": "int", "label": "Limit", "default": 5},
        ],
    },
    "module": "unused",
}


def test_builtin_uninstall_tombstone_survives_sync(db):
    registry.sync_builtin(db, [_DEMO_ENTRY])
    registry.save_config(db, "test.demo", {"limit": 9})
    registry.kv_set(db, "test.demo", "counter", {"n": 1})
    assert registry.get_config(db, "test.demo")["limit"] == 9

    registry.mark_uninstalled(db, "test.demo")
    row = registry.get_row(db, "test.demo")
    assert row is not None  # 墓碑行保留，不删行
    assert row.status == registry.STATUS_UNINSTALLED
    # 配置清除 → 生效配置回到出厂默认；KV 全清
    assert registry.get_config(db, "test.demo")["limit"] == 5
    assert registry.kv_get(db, "test.demo", "counter") is None
    assert registry.is_enabled(db, "test.demo") is False

    # bootstrap 的 sync_builtin 不许复活墓碑、不许恢复配置
    registry.sync_builtin(db, [_DEMO_ENTRY])
    row = registry.get_row(db, "test.demo")
    assert row.status == registry.STATUS_UNINSTALLED
    assert registry.get_config(db, "test.demo")["limit"] == 5


def test_builtin_uninstall_survives_host_bootstrap(db, host_env):
    host_env.bootstrap(db, start_tasks=False)
    assert registry.is_enabled(db, "aetrix.tg-updatedigest") is True
    registry.mark_uninstalled(db, "aetrix.tg-updatedigest")
    host_env.reset_for_tests()
    host_env.bootstrap(db, start_tasks=False)
    row = registry.get_row(db, "aetrix.tg-updatedigest")
    assert row.status == registry.STATUS_UNINSTALLED
    # 未被装载：分发 404
    status, _ = host_env.dispatch(
        db, "aetrix.tg-updatedigest", "admin", "GET", "status")
    assert status == 404


def test_uninstalled_blocks_toggle_and_reinstall_restores(db, host_env):
    host_env.bootstrap(db, start_tasks=False)
    pid = "aetrix.tg-rankpush"
    status, _ = host_env.dispatch(db, pid, "admin", "GET", "status")
    assert status == 200

    registry.mark_uninstalled(db, pid)
    host_env.apply_state(pid)
    status, _ = host_env.dispatch(db, pid, "admin", "GET", "status")
    assert status == 404
    # 已卸载不许走启停，必须走重装
    with pytest.raises(registry.PluginStateError):
        registry.set_enabled(db, pid, True)
    with pytest.raises(registry.PluginStateError):
        registry.set_enabled(db, pid, False)

    row = registry.reinstall(db, pid)
    assert row.status == registry.STATUS_ENABLED
    assert registry.is_enabled(db, pid) is True
    host_env.apply_state(pid)
    status, _ = host_env.dispatch(db, pid, "admin", "GET", "status")
    assert status == 200
    # 非已卸载状态不许重装；未知/非内置不许重装
    with pytest.raises(registry.PluginStateError):
        registry.reinstall(db, pid)
    with pytest.raises(registry.PluginStateError):
        registry.reinstall(db, "acme.ghost")


def test_uninstall_cuts_all_capabilities(db, host_env):
    from backend.plugins import events as plugin_events
    from backend.plugins.scheduler import scheduler as plugin_scheduler

    registry.sync_builtin(db, [{
        "manifest": {
            "id": "test.demo", "name": "Demo", "version": "1.0.0",
            "core_api": ">=1.0 <2.0", "runtime": "inprocess",
            "capabilities": ["routes", "events", "tasks"],
            "config_spec": [], "default_enabled": True},
        "module": "x",
    }])
    seen, ticks = [], []

    def register(ctx):
        ctx.route("GET", "ping", lambda req: (200, {"pong": True}),
                  scope="user")
        ctx.on("seek.fulfilled",
               lambda payload, ctx: seen.append(payload["request_id"]))
        ctx.every("tick", 60.0, lambda: ticks.append(1))

    host_env._register_plugin("test.demo", register)
    status, _ = host_env.dispatch(db, "test.demo", "user", "GET", "ping")
    assert status == 200
    assert ("test.demo", "tick") in plugin_scheduler.registered()

    registry.mark_uninstalled(db, "test.demo")
    host_env.apply_state("test.demo")
    status, _ = host_env.dispatch(db, "test.demo", "user", "GET", "ping")
    assert status == 404
    plugin_events.publish("seek.fulfilled", {"request_id": 3})
    assert seen == []
    assert ("test.demo", "tick") not in plugin_scheduler.registered()
    # 无行非内置 id 分发 404（收口）
    status, _ = host_env.dispatch(db, "acme.ghost", "user", "GET", "ping")
    assert status == 404


def test_mark_uninstalled_rejects_package_source(db):
    db.add(models.PluginRegistry(
        id="acme.demo", name="Acme", version="1.0.0",
        status=registry.STATUS_ENABLED, source=registry.SOURCE_UPLOAD,
        signature_status="official", manifest_json="{}", config_json="{}"))
    db.commit()
    with pytest.raises(registry.PluginStateError):
        registry.mark_uninstalled(db, "acme.demo")
    with pytest.raises(registry.PluginStateError):
        registry.mark_uninstalled(db, "acme.ghost")


# ---------------- 生命周期：可选数据清理（purge） ----------------

def _seed_tickets(db, user, n=2):
    ids = []
    for i in range(n):
        t = models.Ticket(user_id=user.id, title=f"工单{i}", status="open")
        db.add(t)
        db.flush()
        ids.append(t.id)
        db.info["b0_created"]["tickets"].append(t.id)
    msg = models.TicketMessage(ticket_id=ids[0], user_id=user.id,
                               message="你好", is_admin=False)
    db.add(msg)
    db.commit()
    return ids


def _scope_entry(data_scope):
    return {
        "manifest": {
            "id": "test.demo", "name": "Demo", "version": "1.0.0",
            "runtime": "inprocess", "default_enabled": True,
            "config_spec": [], "data_scope": data_scope},
        "module": "unused",
    }


def test_purge_preview_and_scope_enforcement(db):
    user = _mk_user(db)
    _seed_tickets(db, user, n=2)
    # 只声明 tickets：ticket_messages 不在作用域
    registry.sync_builtin(db, [_scope_entry(["tickets"])])

    preview = registry.purge_preview(db, "test.demo")
    assert preview == {"tickets": 2}

    # 启用中不许清数据
    with pytest.raises(registry.PluginStateError):
        registry.purge_data(db, "test.demo", confirm_id="test.demo")
    registry.set_enabled(db, "test.demo", False)
    # 复核 id 不对不动数据
    with pytest.raises(registry.PluginStateError):
        registry.purge_data(db, "test.demo", confirm_id="test.dem")
    assert db.query(models.Ticket).count() == 2

    deleted = registry.purge_data(db, "test.demo", confirm_id="test.demo")
    assert deleted == {"tickets": 2}
    assert db.query(models.Ticket).count() == 0
    # 越界表（未声明）一行不动
    assert db.query(models.TicketMessage).count() == 1


def test_purge_requires_data_scope(db):
    registry.sync_builtin(db, [_DEMO_ENTRY])  # 无 data_scope
    assert registry.purge_preview(db, "test.demo") == {}
    registry.set_enabled(db, "test.demo", False)
    with pytest.raises(registry.PluginStateError):
        registry.purge_data(db, "test.demo", confirm_id="test.demo")


def test_purge_unknown_table_rejected(db):
    registry.sync_builtin(db, [_scope_entry(["no_such_table_xyz"])])
    with pytest.raises(registry.PluginStateError):
        registry.purge_preview(db, "test.demo")


def test_purge_data_deletes_children_before_parents():
    """DV-45 回归：data_scope 按父表在前声明（工单内置清单正是
    ["tickets", "ticket_messages"]）时，purge 必须按 FK 依赖序先
    删子表，否则在开启 FK 约束的库上删父表必撞约束报错。

    本仓测试库（SQLite）默认不开 FK 约束、复现不了，这里用带
    PRAGMA foreign_keys=ON 的独立引擎复现生产 PG 的约束行为。
    """
    from sqlalchemy import create_engine, event
    from sqlalchemy.orm import sessionmaker

    engine = create_engine("sqlite://")

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    models.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        user = models.WebUser(username="dv45fan", password_hash="x")
        session.add(user)
        session.flush()
        ticket = models.Ticket(user_id=user.id, title="工单", status="open")
        session.add(ticket)
        session.flush()
        session.add(models.TicketMessage(
            ticket_id=ticket.id, user_id=user.id, message="你好",
            is_admin=False))
        session.commit()

        # 与工单内置清单同序声明：父表 tickets 在前、子表在后
        registry.sync_builtin(
            session, [_scope_entry(["tickets", "ticket_messages"])])
        registry.set_enabled(session, "test.demo", False)

        deleted = registry.purge_data(
            session, "test.demo", confirm_id="test.demo")
        assert deleted == {"ticket_messages": 1, "tickets": 1}
        assert session.query(models.Ticket).count() == 0
        assert session.query(models.TicketMessage).count() == 0
    finally:
        session.close()
        engine.dispose()
        registry.invalidate_status_cache()


# ---------------- core_api 门面 ----------------

def _ctx(host_env):
    from backend.plugins.host import PluginContext

    return PluginContext(host_env, "test.demo")


def test_ctx_core_facade_surface(db, host_env):
    from backend.plugins import core_api

    ctx = _ctx(host_env)
    core = ctx.core
    for name in ("entitlements", "accounts", "codes", "governance",
                 "tmdb", "library", "servers", "mp_manual", "notify",
                 "audit", "users"):
        assert hasattr(core, name), name
    # MP 手动通道批 2 已收编核心 backend.mp_manual（批 0 时此处是
    # 占位、断言 CoreCapabilityUnavailable）：测试库未配凭据时
    # 调用必须响亮报 MpError，不许静默假成功
    from backend import mp_manual

    with pytest.raises(mp_manual.MpError):
        core.mp_manual.media(db, 1)
    with pytest.raises(mp_manual.MpError):
        core.mp_manual.search_title(db, "片名")
    with pytest.raises(mp_manual.MpError):
        core.mp_manual.start_download(db, {}, {})


def test_core_facade_reads(db, host_env):
    core = _ctx(host_env).core
    user = _mk_user(db)
    db.commit()

    # 权益：无订阅 → None（回落由消费方决定，门面不内置默认值）
    assert core.entitlements.get(
        db, user.id, "media_seek_monthly_limit") is None
    with pytest.raises(KeyError):
        core.entitlements.get(db, user.id, "no_such_key")
    # 账号：无家庭关系时有效用户就是本人、家庭集合只有本人
    eff = core.accounts.effective_user(db, user.id)
    assert eff is not None and eff.id == user.id
    assert core.accounts.effective_user_id(db, user.id) == user.id
    assert core.accounts.family_user_ids(db, user.id) == [user.id]
    # 白名单/治理：普通用户均 False
    assert core.codes.is_whitelist(db, user.id) is False
    assert core.codes.is_whitelist(db, 987654) is False
    assert core.governance.is_frozen(db, user.id) is False
    # 用户只读摘要：不存在的 id 不出现在结果里
    brief = core.users.brief(db, [user.id, 987654])
    assert brief == {user.id: {"id": user.id, "username": "b0fan"}}


def test_core_facade_library(db, host_env):
    from backend.emby_server import models as em

    core = _ctx(host_env).core
    created = db.info["b0_created"]
    lib = em.Library(guid="b0lib", name="批0测试库")
    db.add(lib)
    db.flush()
    created["libraries"].append(lib.id)

    def mk_item(**kw):
        item = em.MediaItem(library_id=lib.id, **kw)
        db.add(item)
        db.flush()
        created["items"].append(item.id)
        return item

    movie = mk_item(guid="b0m1", item_type="movie", name="批零测试片",
                    tmdb_id="777001", production_year=2024)
    mk_item(guid="b0m2", item_type="movie", name="批零隐藏片",
            tmdb_id="777002", is_hidden=True)
    series = mk_item(guid="b0s1", item_type="series", name="批零剧")
    mk_item(guid="b0e1", item_type="episode", name="第一集",
            series_id=series.id, season_number=1, episode_number=1)
    mk_item(guid="b0e2", item_type="episode", name="第二集",
            series_id=series.id, season_number=1, episode_number=2)
    ev = em.PlayStartEvent(user_id=None, item_id=movie.id)
    db.add(ev)
    db.flush()
    created["events"].append(ev.id)
    db.commit()

    hit = core.library.find_by_tmdb(db, "777001")
    assert hit is not None and hit.id == movie.id
    assert core.library.find_by_tmdb(db, "777002") is None  # 隐藏不算在库
    assert core.library.find_by_tmdb(db, "") is None
    assert core.library.find_by_tmdb(db, "000000") is None

    by_title = core.library.find_by_title(db, "批零测试")
    assert by_title is not None and by_title.id == movie.id
    by_kind = core.library.find_by_title(db, "批零", item_type="series")
    assert by_kind is not None and by_kind.id == series.id
    # 年份不符且条目有年份 → 不命中（与 library_hit 同口径）
    assert core.library.find_by_title(db, "批零测试", year=1999) is None

    assert core.library.series_episode_map(db, series.id) == {1: [1, 2]}
    assert core.library.recent_play_starts(db, 5) >= 1


def test_core_facade_bridges(db, host_env, monkeypatch):
    core = _ctx(host_env).core
    user = _mk_user(db)
    req = models.MovieRequest(user_id=user.id, movie_name="门面测试片",
                              status="pending")
    db.add(req)
    db.commit()

    # notify.staff → notifications.notify_staff_users（async 单点桥接）
    import backend.notifications as notifications

    staff_calls = {}

    async def fake_staff(db_, title, content, message_type="system",
                         related_id=None):
        staff_calls.update(title=title, message_type=message_type,
                           related_id=related_id)
        return 3

    monkeypatch.setattr(notifications, "notify_staff_users", fake_staff)
    n = core.notify.staff(db, "新工单", "内容", message_type="ticket",
                          related_id=9)
    assert n == 3
    assert staff_calls["message_type"] == "ticket"
    assert staff_calls["related_id"] == 9

    # notify.user_event → notify_admin_event_quiet
    event_calls = {}

    async def fake_quiet(event_type, log_ctx="", **kwargs):
        event_calls.update(event_type=event_type, **kwargs)
        return True

    monkeypatch.setattr(notifications, "notify_admin_event_quiet", fake_quiet)
    ok = core.notify.user_event(
        "ticket.replied", user_id=user.id, title="回复", content="已处理",
        related_id=9)
    assert ok is True
    assert event_calls["event_type"] == "ticket.replied"
    assert event_calls["user_id"] == user.id

    # servers.push_media_seek：门面按 id 取行再转调核心单点
    import backend.servers as servers_mod

    push_calls = {}

    async def fake_push(db_, request, target, link="", realm_id=None):
        push_calls.update(request_id=request.id, target=target)
        return {"ok": True, "target": target}

    monkeypatch.setattr(servers_mod, "push_media_seek", fake_push)
    out = core.servers.push_media_seek(db, req.id, "moviepilot")
    assert out == {"ok": True, "target": "moviepilot"}
    assert push_calls["request_id"] == req.id
    out = core.servers.push_media_seek(db, 987654, "moviepilot")
    assert out["ok"] is False  # 求片不存在：不调单点、明确失败

    # audit.write → admin_core._audit 落 AdminLog
    core.audit.write(db, user, "plugin_batch0_probe", "plugin", None,
                     {"k": 1})
    db.commit()
    log = (db.query(models.AdminLog)
           .filter(models.AdminLog.action == "plugin_batch0_probe").first())
    assert log is not None and log.admin_user_id == user.id


def test_core_facade_tmdb(db, host_env, monkeypatch):
    from backend.emby_server import tmdb as tmdb_mod

    core = _ctx(host_env).core
    client = tmdb_mod.tmdb_client
    monkeypatch.setattr(client, "search",
                        lambda name, year, kind: [{"id": 11, "q": name}])
    monkeypatch.setattr(client, "search_candidates",
                        lambda name, kind, limit=6: [{"id": 12}])
    monkeypatch.setattr(client, "details",
                        lambda tmdb_id, kind: {"seasons": [{"season_number": 1}]})
    monkeypatch.setattr(client, "season_episodes",
                        lambda tmdb_id, sn: [{"episode_number": 1}])

    assert core.tmdb.search(db, "片名", 2024, "movie") == [{"id": 11, "q": "片名"}]
    assert core.tmdb.search_candidates(db, "片名", "series") == [{"id": 12}]
    assert core.tmdb.seasons(db, "42") == [{"season_number": 1}]
    assert core.tmdb.season_episodes(db, "42", 1) == [{"episode_number": 1}]
    assert isinstance(core.tmdb.configured(), bool)
    base = core.tmdb.image_base(db)
    assert isinstance(base, str) and base.startswith("http")


# ---------------- 管理端 API：生命周期端点 ----------------

def _admin_client(db, host_env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api import admin_plugins
    from backend.api.admin_core import get_current_admin
    from backend.database import get_db

    admin = models.WebUser(username="b0root", password_hash="x",
                           is_staff=True, admin_role="admin")
    db.add(admin)
    db.commit()
    db.info["b0_created"]["users"].append(admin.id)
    app = FastAPI()
    app.include_router(admin_plugins.router)
    app.dependency_overrides[get_current_admin] = lambda: admin
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def test_admin_api_builtin_uninstall_and_reinstall(db, host_env):
    host_env.bootstrap(db, start_tasks=False)
    client = _admin_client(db, host_env)
    pid = "aetrix.tg-updatedigest"

    detail = client.get(f"/api/admin/plugins/{pid}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["data_scope"] == []
    assert body["pending_counts"] == {}

    resp = client.delete(f"/api/admin/plugins/{pid}")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "uninstalled"
    # 墓碑行还在列表里，状态已卸载
    listing = client.get("/api/admin/plugins").json()["plugins"]
    row = next(p for p in listing if p["id"] == pid)
    assert row["status"] == "uninstalled"
    # 已卸载不许启停
    assert client.post(f"/api/admin/plugins/{pid}/enable").status_code == 400
    assert client.post(f"/api/admin/plugins/{pid}/disable").status_code == 400
    # 重装恢复
    resp = client.post(f"/api/admin/plugins/{pid}/reinstall")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "enabled"
    # 审计齐全
    actions = {r.action for r in db.query(models.AdminLog).all()}
    assert "plugin_uninstall" in actions
    assert "plugin_reinstall" in actions


def test_admin_api_purge_flow(db, host_env):
    user = _mk_user(db)
    _seed_tickets(db, user, n=2)
    registry.sync_builtin(db, [_scope_entry(["tickets"])])
    client = _admin_client(db, host_env)
    pid = "test.demo"

    preview = client.get(f"/api/admin/plugins/{pid}/purge-preview")
    assert preview.status_code == 200, preview.text
    assert preview.json()["tables"] == {"tickets": 2}
    assert preview.json()["total"] == 2

    # 启用中清数据 → 400
    resp = client.post(f"/api/admin/plugins/{pid}/purge-data",
                       json={"confirm_id": pid})
    assert resp.status_code == 400
    assert client.post(f"/api/admin/plugins/{pid}/disable").status_code == 200
    # 复核 id 不对 → 400 且数据不动
    resp = client.post(f"/api/admin/plugins/{pid}/purge-data",
                       json={"confirm_id": "test.dem"})
    assert resp.status_code == 400
    assert db.query(models.Ticket).count() == 2
    # 正确复核 → 清理完成、独立审计
    resp = client.post(f"/api/admin/plugins/{pid}/purge-data",
                       json={"confirm_id": pid})
    assert resp.status_code == 200, resp.text
    assert resp.json()["tables"] == {"tickets": 2}
    assert db.query(models.Ticket).count() == 0
    actions = {r.action for r in db.query(models.AdminLog).all()}
    assert "plugin_purge_data" in actions

    # 无 data_scope 的插件清数据 → 400（先 bootstrap 让试点登记在册）
    host_env.bootstrap(db, start_tasks=False)
    resp = client.post("/api/admin/plugins/aetrix.tg-rankpush/purge-data",
                       json={"confirm_id": "aetrix.tg-rankpush"})
    assert resp.status_code == 400
