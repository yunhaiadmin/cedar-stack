"""插件体系一期专项测试：清单/签名/注册表/事件/宿主四类契约/包安装/
试点接线（播报门控、Bangumi 门面）/后台任务注册表。

验收口径落地：禁用试点插件后四类能力（接口 404、事件不再达、元数据
钩子不调用、计划任务不再跑）全部断开，重新启用即恢复——见
test_host_four_capabilities_toggle 与 test_proactive_plugin_gate。
"""
from __future__ import annotations

import time

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend import models
from backend.plugins import registry


@pytest.fixture()
def db():
    """用应用自身的 SessionLocal 库：宿主/注册表的无参路径（进程内
    单例）读的正是这个库，测试必须与它同库才测得真（生产同口径）。
    用例后清掉本文件写过的行，避免污染同 worker 的其他文件。"""
    from backend import database

    models.Base.metadata.create_all(database.engine)
    session = database.SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        for model in (models.PluginRegistry, models.PluginKV,
                      models.TgProactiveNotice, models.MovieRequest):
            session.query(model).delete()
        session.query(models.WebUser).filter(
            models.WebUser.username.in_(["fan1", "root"])).delete(
            synchronize_session=False)
        session.query(models.AdminLog).filter(
            models.AdminLog.action.like("plugin_%")).delete(
            synchronize_session=False)
        session.commit()
        session.close()
        registry.invalidate_status_cache()


@pytest.fixture()
def host_env(db):
    """宿主单例隔离：用例前后清注册/订阅/任务与状态缓存。"""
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


# ---------------- manifest ----------------

def test_manifest_valid_and_core_api_range():
    from backend.plugins.manifest import core_api_compatible, parse_manifest

    m = parse_manifest({
        "id": "acme.demo", "name": "Demo", "version": "1.2.3",
        "core_api": ">=1.0 <2.0", "capabilities": ["routes", "tasks"],
        "config_spec": [{"key": "api_key", "type": "secret", "label": "Key"}],
    })
    assert m.id == "acme.demo"
    assert m.config_spec[0]["key"] == "api_key"
    assert core_api_compatible(">=1.0 <2.0")
    assert core_api_compatible("==1.1")
    assert not core_api_compatible(">=2.0")
    assert not core_api_compatible("")


@pytest.mark.parametrize("bad", [
    {"id": "nodot", "name": "x", "version": "1.0.0", "core_api": ">=1.0"},
    {"id": "a.b", "name": "x", "version": "1.0", "core_api": ">=1.0"},
    {"id": "a.b", "name": "x", "version": "1.0.0", "core_api": ">=9.0"},
    {"id": "a.b", "name": "x", "version": "1.0.0", "core_api": ">=1.0",
     "capabilities": ["fly"]},
    {"id": "a.b", "name": "x", "version": "1.0.0", "core_api": ">=1.0",
     "config_spec": [{"key": "k", "type": "wat"}]},
])
def test_manifest_rejects_bad(bad):
    from backend.plugins.manifest import ManifestError, parse_manifest

    with pytest.raises(ManifestError):
        parse_manifest(bad)


# ---------------- signing ----------------

def test_signing_util_matches_license_client():
    from backend import license_client, signing_util

    payload = {"b": 1, "a": "x", "nested": {"z": [1, 2]}}
    assert signing_util.canonical_bytes(payload) == \
        license_client.canonical_bytes(payload)

    priv, pub = signing_util.generate_keypair()
    sig = signing_util.sign_message(b"hello", priv)
    assert signing_util.verify_signature(b"hello", sig, pub)
    assert not signing_util.verify_signature(b"hell0", sig, pub)
    # 授权令牌验签口径不变：走 license_client 的入口同样成立
    token_payload = {"license_id": "LIC-1", "plan": "pro"}
    token_sig = signing_util.sign_message(
        license_client.canonical_bytes(token_payload), priv)
    assert license_client.verify_token_signature(token_payload, token_sig, pub)
    assert not license_client.verify_token_signature(
        token_payload, token_sig, signing_util.generate_keypair()[1])


# ---------------- registry ----------------

def test_registry_defaults_and_toggle(db):
    # 无行 = 启用（兼容口径：插件体系上线前的存量功能不许被误关）
    assert registry.is_enabled(db, "aetrix.proactive-notify") is True
    registry.sync_builtin(db, [{
        "manifest": {"id": "test.demo", "name": "Demo", "version": "1.0.0",
                     "runtime": "inprocess", "default_enabled": True},
        "module": "unused",
    }])
    assert registry.is_enabled(db, "test.demo") is True
    registry.set_enabled(db, "test.demo", False)
    assert registry.is_enabled(db, "test.demo") is False
    registry.set_enabled(db, "test.demo", True)
    assert registry.is_enabled(db, "test.demo") is True


def test_registry_kv_and_config(db):
    registry.sync_builtin(db, [{
        "manifest": {
            "id": "test.demo", "name": "Demo", "version": "1.0.0",
            "runtime": "inprocess", "default_enabled": True,
            "config_spec": [
                {"key": "api_key", "type": "secret", "label": "Key"},
                {"key": "limit", "type": "int", "label": "Limit",
                 "default": 5},
                {"key": "on", "type": "bool", "label": "On"},
            ]},
        "module": "unused",
    }])
    registry.kv_set(db, "test.demo", "counter", {"n": 3})
    assert registry.kv_get(db, "test.demo", "counter") == {"n": 3}
    assert registry.kv_get(db, "test.demo", "missing", "d") == "d"
    assert registry.kv_purge(db, "test.demo") == 1

    cfg = registry.save_config(db, "test.demo",
                               {"api_key": "s3cr3t", "limit": "9", "on": True})
    assert cfg["api_key"] == "s3cr3t" and cfg["limit"] == 9 and cfg["on"]
    # secret 传掩码 = 不改
    cfg = registry.save_config(db, "test.demo", {"api_key": "******"})
    assert cfg["api_key"] == "s3cr3t"
    with pytest.raises(registry.PluginStateError):
        registry.save_config(db, "test.demo", {"nope": 1})
    with pytest.raises(registry.PluginStateError):
        registry.save_config(db, "test.demo", {"limit": "abc"})


# ---------------- events ----------------

def test_event_bus_delivery_and_gating():
    from backend.plugins.events import EventBus

    bus = EventBus()
    seen = []
    bus.subscribe("p.one", "seek.fulfilled",
                  lambda payload, ctx: seen.append(payload["request_id"]))
    assert bus.publish("seek.fulfilled", {"request_id": 7}) == 1
    assert seen == [7]

    bus.set_enabled_checker(lambda pid: False)
    assert bus.publish("seek.fulfilled", {"request_id": 8}) == 0
    assert seen == [7]

    bus.set_enabled_checker(None)
    bus.unsubscribe_plugin("p.one")
    assert bus.publish("seek.fulfilled", {"request_id": 9}) == 0


def test_event_bus_handler_failure_isolated():
    from backend.plugins.events import EventBus

    bus = EventBus()
    errors = []
    bus.set_error_hook(lambda pid, comp, exc: errors.append((pid, comp)))

    def boom(payload, ctx):
        raise RuntimeError("plugin down")

    bus.subscribe("p.bad", "item.added", boom)
    bus.subscribe("p.good", "item.added", lambda payload, ctx: None)
    # 一个插件炸了不许拖累其他订阅者，publish 本身不抛
    assert bus.publish("item.added", {"item_id": 1}) == 1
    assert errors == [("p.bad", "item.added")]
    assert bus.publish("nope.event", {}) == 0


# ---------------- host：四类契约全周期（验收口径） ----------------

_DEMO_MANIFEST = {
    "id": "test.demo", "name": "Demo", "version": "1.0.0",
    "core_api": ">=1.0 <2.0", "runtime": "inprocess",
    "capabilities": ["routes", "events", "metadata", "tasks"],
    "config_spec": [], "default_enabled": True,
}


class _DemoProvider:
    source_id = "demo"

    def __init__(self):
        self.search_calls = 0

    def search(self, title, year=None, kind=""):
        self.search_calls += 1
        return [{"id": "d1", "name": title}]

    def fetch(self, external_id):
        return [{"name": "演员甲"}]


def _register_demo(host, provider, events_seen, ticks):
    def register(ctx):
        ctx.route("GET", "ping",
                  lambda req: (200, {"pong": True, "q": req["query"]}),
                  scope="user")
        ctx.on("seek.fulfilled",
               lambda payload, ctx: events_seen.append(payload["request_id"]))
        ctx.metadata_provider(provider)
        ctx.every("tick", 60.0, lambda: ticks.append(1))

    host._register_plugin("test.demo", register)


def test_host_four_capabilities_toggle(db, host_env, monkeypatch):
    from backend.plugins import events as plugin_events
    from backend.plugins.scheduler import scheduler as plugin_scheduler

    host = host_env
    registry.sync_builtin(db, [{"manifest": _DEMO_MANIFEST, "module": "x"}])
    provider, events_seen, ticks = _DemoProvider(), [], []
    _register_demo(host, provider, events_seen, ticks)

    # 启用态：四类能力全通
    status, payload = host.dispatch(db, "test.demo", "user", "GET", "ping",
                                    query={"a": "1"})
    assert status == 200 and payload["pong"] is True
    assert plugin_events.publish("seek.fulfilled", {"request_id": 5}) >= 1
    assert events_seen == [5]
    assert host.metadata_search("demo", "某片", 2024, "movie") == \
        [{"id": "d1", "name": "某片"}]
    assert provider.search_calls == 1
    assert ("test.demo", "tick") in plugin_scheduler.registered()

    # 禁用（模拟管理端启停）：四类能力全断，不重启进程
    registry.set_enabled(db, "test.demo", False)
    host.apply_state("test.demo")
    status, _ = host.dispatch(db, "test.demo", "user", "GET", "ping")
    assert status == 404
    plugin_events.publish("seek.fulfilled", {"request_id": 6})
    assert events_seen == [5]
    assert host.metadata_search("demo", "某片", 2024, "movie") is None
    assert provider.search_calls == 1  # 钩子没被调用
    assert ("test.demo", "tick") not in plugin_scheduler.registered()

    # 重新启用：全部恢复（register 由 _load_one 经 BUILTIN_MODULES 找，
    # 这里 monkeypatch 一个演示模块进去）
    import backend.plugins.builtin as builtin_pkg

    class _Mod:
        @staticmethod
        def register(ctx):
            _register_demo(host, provider, events_seen, ticks)

    monkeypatch.setitem(builtin_pkg.BUILTIN_MODULES, "test.demo",
                        lambda: _Mod)
    registry.set_enabled(db, "test.demo", True)
    host.apply_state("test.demo")
    status, _ = host.dispatch(db, "test.demo", "user", "GET", "ping")
    assert status == 200
    plugin_events.publish("seek.fulfilled", {"request_id": 7})
    assert events_seen == [5, 7]
    assert host.metadata_search("demo", "某片") is not None
    assert ("test.demo", "tick") in plugin_scheduler.registered()


def test_scheduler_runs_and_stops_with_plugin():
    from backend.plugins.scheduler import PluginScheduler

    sched = PluginScheduler()
    runs = []
    sched.register("p.x", "t", 0.2, lambda: runs.append(1))
    sched.start()
    try:
        deadline = time.monotonic() + 3
        while not runs and time.monotonic() < deadline:
            time.sleep(0.05)
        assert runs, "调度器没跑起已登记任务"
        sched.set_enabled_checker(lambda pid: False)
        sched.unregister_plugin("p.x")
        assert sched.registered() == []
    finally:
        sched.stop()


# ---------------- packages ----------------

_PKG_MANIFEST = {
    "id": "acme.demo", "name": "Acme Demo", "version": "1.0.0",
    "core_api": ">=1.0 <2.0", "runtime": "inprocess",
    "capabilities": ["routes"], "config_spec": [], "default_enabled": True,
}
_PKG_CODE = (
    "def register(ctx):\n"
    "    ctx.route('GET', 'ping', lambda req: (200, {'pong': True}),"
    " scope='user')\n"
)


@pytest.fixture()
def pkg_env(db, monkeypatch, tmp_path):
    from backend import signing_util

    priv, pub = signing_util.generate_keypair()
    monkeypatch.setenv("AETRIX_PLUGIN_OFFICIAL_PUBKEY", pub)
    monkeypatch.setenv("AETRIX_PLUGIN_DIR", str(tmp_path / "plugins"))
    return priv, pub


def test_package_install_verify_and_load(db, host_env, pkg_env):
    from backend.plugins import packages

    priv, _pub = pkg_env
    data = packages.build_package(
        _PKG_MANIFEST, {"plugin/__init__.py": _PKG_CODE.encode()}, priv)
    row = packages.install_package(db, data)
    assert row.signature_status == "official"
    assert row.status == "enabled"
    ok, reason = packages.verify_installed(row)
    assert ok, reason
    # 已装插件经宿主装载，路由可达
    status, payload = host_env.dispatch(db, "acme.demo", "user", "GET", "ping")
    assert status == 200 and payload["pong"] is True
    host_env._clear_plugin("acme.demo")


def test_package_rejects_tamper_and_wrong_key(db, pkg_env):
    import io
    import zipfile

    from backend import signing_util
    from backend.plugins import packages

    priv, _pub = pkg_env
    data = packages.build_package(
        _PKG_MANIFEST, {"plugin/__init__.py": _PKG_CODE.encode()}, priv)
    # 篡改代码文件（哈希对不上）
    zf = zipfile.ZipFile(io.BytesIO(data))
    items = {n: zf.read(n) for n in zf.namelist()}
    items["plugin/__init__.py"] = b"# tampered\n" + items["plugin/__init__.py"]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as out:
        for name, blob in items.items():
            out.writestr(name, blob)
    with pytest.raises(packages.PackageError):
        packages.install_package(db, buf.getvalue())
    # 别的私钥签的包（非官方）
    other_priv, _ = signing_util.generate_keypair()
    foreign = packages.build_package(
        _PKG_MANIFEST, {"plugin/__init__.py": _PKG_CODE.encode()}, other_priv)
    with pytest.raises(packages.PackageError):
        packages.install_package(db, foreign)
    # 官方前缀 id 也必须官方钥：换 id 用野钥签照样拒
    officialish = dict(_PKG_MANIFEST, id="aetrix.evil")
    foreign2 = packages.build_package(
        officialish, {"plugin/__init__.py": _PKG_CODE.encode()}, other_priv)
    with pytest.raises(packages.PackageError):
        packages.install_package(db, foreign2)


def test_enable_reverification_blocks_tampered_install(db, host_env, pkg_env):
    from pathlib import Path

    from backend.plugins import packages

    priv, _pub = pkg_env
    data = packages.build_package(
        _PKG_MANIFEST, {"plugin/__init__.py": _PKG_CODE.encode()}, priv)
    row = packages.install_package(db, data)
    registry.set_enabled(db, "acme.demo", False)
    # 落盘后篡改代码：启用时复验必须拦下并置 error
    entry = Path(row.install_path) / "plugin" / "__init__.py"
    entry.write_bytes(b"# tampered after install\n")
    with pytest.raises(registry.PluginStateError):
        registry.set_enabled(db, "acme.demo", True)
    db.expire_all()
    assert registry.get_row(db, "acme.demo").status == "error"


# ---------------- 试点接线 ----------------

def test_builtin_bootstrap_registers_four_pilots(db, host_env):
    from backend.plugins.builtin import BUILTIN_MANIFESTS

    result = host_env.bootstrap(db, start_tasks=False)
    ids = {entry["manifest"]["id"] for entry in BUILTIN_MANIFESTS}
    # 四个一期试点 + 批 1 工单（aetrix.tickets）
    assert ids == {"aetrix.proactive-notify", "aetrix.tg-rankpush",
                   "aetrix.tg-updatedigest", "aetrix.meta-bangumi",
                   "aetrix.tickets"}
    assert set(result["loaded"]) == ids
    rows = {row.id: row for row in registry.list_rows(db)}
    assert set(rows) == ids
    assert all(row.signature_status == "builtin" for row in rows.values())
    # 管理端状态路由（试点插件的 routes 能力）在位
    status, payload = host_env.dispatch(
        db, "aetrix.proactive-notify", "admin", "GET", "status")
    assert status == 200 and "store_arrival_enabled" in payload


def test_proactive_plugin_gate(db, host_env, monkeypatch):
    """播报试点：事件入队 + flush 在插件禁用后整体停摆（旧功能开关仍开）。"""
    from backend import models as core_models
    from backend.tg_bot import proactive

    monkeypatch.setenv("TG_PROACTIVE_FLUSHER", "0")
    host_env.bootstrap(db, start_tasks=False)

    user = core_models.WebUser(username="fan1", password_hash="x",
                               telegram_id=4242)
    db.add(user)
    db.flush()
    req = core_models.MovieRequest(user_id=user.id, movie_name="测试片",
                                   status="completed")
    db.add(req)
    db.commit()

    from backend.plugins import events as plugin_events

    delivered = plugin_events.publish(
        "seek.fulfilled", {"request_id": req.id}, session=db)
    db.commit()
    assert delivered >= 1
    claims = db.query(core_models.TgProactiveNotice).all()
    assert len(claims) == 1

    # 禁用插件：事件不再入队、flush 直接返回 0（功能开关本身没关）
    registry.set_enabled(db, "aetrix.proactive-notify", False)
    host_env.apply_state("aetrix.proactive-notify")
    req2 = core_models.MovieRequest(user_id=user.id, movie_name="第二部",
                                    status="completed")
    db.add(req2)
    db.commit()
    plugin_events.publish("seek.fulfilled", {"request_id": req2.id},
                          session=db)
    db.commit()
    assert db.query(core_models.TgProactiveNotice).count() == 1
    assert proactive.note_store_request_completed(db, req2) == 0
    assert proactive.flush_due(db) == 0

    # 重新启用恢复
    registry.set_enabled(db, "aetrix.proactive-notify", True)
    host_env.apply_state("aetrix.proactive-notify")
    plugin_events.publish("seek.fulfilled", {"request_id": req2.id},
                          session=db)
    db.commit()
    assert db.query(core_models.TgProactiveNotice).count() == 2


def test_bangumi_metadata_gate(db, host_env, monkeypatch):
    """元数据试点：enrich 的 Bangumi 兜底经门面走，禁用插件后不调用。"""
    from backend.emby_server import altmeta

    calls = {"search": 0, "fetch": 0}

    def fake_search(title, year, kind, interval):
        calls["search"] += 1
        return {"id": 123, "name": title}

    def fake_fetch(bgm_id, interval):
        calls["fetch"] += 1
        return [{"name": "声优甲"}]

    monkeypatch.setattr(altmeta, "search_bangumi", fake_search)
    monkeypatch.setattr(altmeta, "fetch_bangumi_characters", fake_fetch)
    monkeypatch.setattr(altmeta, "min_interval_bangumi", lambda db: 0.0)

    host_env.bootstrap(db, start_tasks=False)
    assert host_env.metadata_search("bangumi", "某动画", 2023, "tv") == \
        {"id": 123, "name": "某动画"}
    assert host_env.metadata_fetch("bangumi", "123") == [{"name": "声优甲"}]
    assert calls == {"search": 1, "fetch": 1}

    registry.set_enabled(db, "aetrix.meta-bangumi", False)
    host_env.apply_state("aetrix.meta-bangumi")
    assert host_env.metadata_search("bangumi", "某动画", 2023, "tv") is None
    assert host_env.metadata_fetch("bangumi", "123") is None
    assert calls == {"search": 1, "fetch": 1}  # 钩子一次都没再被调用


# ---------------- 后台任务注册表（调度器收编） ----------------

def test_background_task_registry_shape():
    from backend import background_tasks as bt

    worker = bt.task_names(bt.CONTEXT_WORKER)
    monolith = bt.task_names(bt.CONTEXT_MONOLITH)
    # worker 全集 = 旧 worker.py 第 7 步名单（顺序与命名逐字一致）+ 插件宿主
    assert worker == [
        "janitor", "enrich_worker", "probe_worker", "license_client",
        "subtitle_scan_worker", "merge_versions_worker",
        "missing_episodes_worker", "mp_episode_fill", "seek_fulfill_worker",
        "refresh_person_worker", "reminders", "system_alerts", "auto_scan",
        "dynamic_library", "tg_bot_poller", "change_watcher",
        "drive_changes", "pan115_mirror",
        "fs_watcher", "list_projection", "item_sort_projection",
        "variant_availability_probe", "drive_cred_maintenance",
        "cover_mirror", "transfer_variant", "episode_still_worker",
        "plugins_host", "cover_daily_rotation",
    ]
    # monolith 子集 = 旧 main.py lifespan 的非 api 名单（顺序一致）
    assert monolith == [
        "janitor", "sa_premint", "enrich_worker", "probe_worker",
        "license_client", "reminders", "system_alerts", "auto_scan",
        "dynamic_library", "change_watcher", "fs_watcher",
        "cover_daily_rotation",
    ]


def test_background_task_runner_isolates_failures(monkeypatch):
    from backend import background_tasks as bt

    ran = []

    def ok(name):
        def _fn():
            ran.append(name)
            return True
        return _fn

    def boom():
        raise RuntimeError("start failed")

    specs = [
        bt.TaskSpec("a", (bt.CONTEXT_WORKER,), ok("a")),
        bt.TaskSpec("bad", (bt.CONTEXT_WORKER,), boom),
        bt.TaskSpec("off", (bt.CONTEXT_WORKER,), lambda: False,
                    not_started_log="off 未开启"),
        bt.TaskSpec("b", (bt.CONTEXT_WORKER,), ok("b")),
        bt.TaskSpec("mono", (bt.CONTEXT_MONOLITH,), ok("mono")),
    ]
    monkeypatch.setattr(bt, "TASK_SPECS", specs)
    started = bt.start_background_tasks(bt.CONTEXT_WORKER)
    assert started == ["a", "b"]  # 失败/未开启不进 started，其余照跑
    assert ran == ["a", "b"]


# ---------------- 管理端 API ----------------

def test_admin_plugins_api_flow(db, host_env, pkg_env):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api import admin_plugins, plugin_dispatch
    from backend.api.admin_core import get_current_admin
    from backend.api.user import get_current_user
    from backend.database import get_db

    host_env.bootstrap(db, start_tasks=False)
    admin = models.WebUser(username="root", password_hash="x",
                           is_staff=True, admin_role="admin")
    db.add(admin)
    db.commit()

    app = FastAPI()
    app.include_router(admin_plugins.router)
    app.include_router(plugin_dispatch.admin_router)
    app.include_router(plugin_dispatch.user_router)
    app.dependency_overrides[get_current_admin] = lambda: admin
    app.dependency_overrides[get_current_user] = lambda: admin
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app)

    listing = client.get("/api/admin/plugins")
    assert listing.status_code == 200
    ids = {p["id"] for p in listing.json()["plugins"]}
    assert "aetrix.proactive-notify" in ids

    # 试点插件的管理路由经分发可达
    resp = client.get("/api/admin/plugins/aetrix.tg-rankpush/ext/status")
    assert resp.status_code == 200

    # 禁用 → 分发 404；启用 → 恢复
    resp = client.post("/api/admin/plugins/aetrix.tg-rankpush/disable")
    assert resp.status_code == 200
    assert resp.json()["status"] == "disabled"
    resp = client.get("/api/admin/plugins/aetrix.tg-rankpush/ext/status")
    assert resp.status_code == 404
    resp = client.post("/api/admin/plugins/aetrix.tg-rankpush/enable")
    assert resp.status_code == 200
    resp = client.get("/api/admin/plugins/aetrix.tg-rankpush/ext/status")
    assert resp.status_code == 200

    # 安装官方签名包 → 出现在列表里且路由可达；卸载后消失
    from backend.plugins import packages

    priv, _pub = pkg_env
    data = packages.build_package(
        _PKG_MANIFEST, {"plugin/__init__.py": _PKG_CODE.encode()}, priv)
    resp = client.post(
        "/api/admin/plugins/install",
        files={"file": ("acme.aetrixpkg", data, "application/octet-stream")})
    assert resp.status_code == 200, resp.text
    assert resp.json()["signature_status"] == "official"
    resp = client.get("/api/plugins/acme.demo/ping")
    assert resp.status_code == 200 and resp.json()["pong"] is True
    resp = client.delete("/api/admin/plugins/acme.demo")
    assert resp.status_code == 200
    resp = client.get("/api/plugins/acme.demo/ping")
    assert resp.status_code == 404
    host_env._clear_plugin("acme.demo")
