# -*- coding: utf-8 -*-
"""Go 协议面灰度开关接线（迁移第 5 步灰度接线 G4：session 会话片）。

钉死口径（protocol-spec §5 会话面分级＋§10 第 3 条接线点、
设计稿 §1.2 会话行）：

- 拦截点只在 ``session_routes`` 包装层：上报在键归一化之后、
  compat 本体之前；停播在 ``stop_session_checked`` 本体之前。
  不在 compat handler 顶部另挂。
- 分桶键＝session_key 黏性（不是 user_id）：判定是会话键的纯
  函数 ``md5("go_proto:session:{key}")`` 前 8 位 hex % 100 <
  会话片有效比例（片键优先全局）；同一会话 Playing→Progress
  →Stopped 全程同侧。session_key 缺失/为空恒不进 Go。
- **用户白名单不参与会话片判定**（与 reads/writes 不同）：
  percent=0 时白名单用户也恒走 Python。
- 回落按端点分类：Playing/Stopped/停播是写类材质事件 → 写面
  三态（仅未派发可回落；已派发结果未知回 502＋
  outcome=dispatched_unknown 打点，不重发）；Progress 是高频
  幂等上报 → 读片二态（传输失败/Go 5xx 回落 Python 本地处理，
  4xx 权威透传）。
- S4 清单内无会话键可凭的端点不接线、恒走 Python：GET
  /Sessions（列表读）、POST /Sessions/Capabilities（空壳）、
  POST /Sessions/Logout（令牌域写）——会话片 100% 时也如此。
"""
import asyncio
import hashlib
import os
import types

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

from backend import models as base_models
from backend.emby_server import go_proto as gp
from backend.emby_server import models as em
from backend.integrations import store


@pytest.fixture()
def db_factory():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False},
        poolclass=StaticPool)
    base_models.Base.metadata.create_all(engine)
    em.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


@pytest.fixture()
def db(db_factory):
    session = db_factory()
    store.invalidate()
    yield session
    session.close()
    store.invalidate()


def _set(db, **values):
    from backend import config_service
    config_service.save_config(db, values, schema="go_proto",
                               descriptions=gp.DESCRIPTIONS)
    db.commit()
    store.invalidate()


def _user(uid):
    return types.SimpleNamespace(id=uid)


def _request(path="/emby/Sessions/Playing", query=b"", headers=None,
             method="POST", body=None):
    raw_path = path.encode("latin-1")
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": raw_path,
        "query_string": query,
        "headers": [
            (k.lower().encode("latin-1"), v.encode("latin-1"))
            for k, v in (headers or {}).items()
        ],
        "client": ("172.18.0.1", 12345),
        "server": ("api", 8000),
        "scheme": "http",
    }
    req = Request(scope)
    if body is not None:
        req._body = body
    return req


def _mock_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def _collect(resp):
    async def _run():
        chunks = []
        async for chunk in resp.body_iterator:
            chunks.append(chunk)
        return b"".join(
            c if isinstance(c, bytes) else c.encode() for c in chunks)
    return asyncio.run(_run())


def _session_req(key="sess-alpha", path="/emby/Sessions/Playing",
                 method="POST"):
    import json as _json
    body = _json.dumps(
        {"PlaySessionId": key, "ItemId": "abc"}).encode()
    return _request(path, method=method,
                    headers={"X-Emby-Token": "tok",
                             "Content-Type": "application/json"},
                    body=body)


# ---------------------------------------------------------------------------
# 分桶向量（与 hashlib 独立算出互证）与判定
# ---------------------------------------------------------------------------

def test_session_bucket_vectors():
    def expect(key):
        raw = f"go_proto:session:{key}".encode("utf-8")
        return int(hashlib.md5(raw).hexdigest()[:8], 16) % 100

    # 字面量钉死（独立算出）：命名空间与用户片/静态片互不串扰
    assert gp.bucket_for_session("sess-alpha") == 1
    assert gp.bucket_for_session("sess-beta") == 94
    assert gp.bucket_for_session("sess-gamma") == 33
    assert gp.bucket_for_session("abc123") == 19
    for key in ("sess-alpha", "sess-beta", "sess-gamma", "abc123",
                "key-002", "s" + "a" * 32):
        assert gp.bucket_for_session(key) == expect(key)


def test_session_default_off_without_rows(db):
    assert gp.pick_go_proto_session(db, "sess-alpha") is False
    ok, base = gp.go_proto_session_route(db, "sess-alpha")
    assert ok is False
    assert base == gp.GO_PROTO_BASE_URL_DEFAULT


def test_session_missing_key_never_picked(db):
    _set(db, go_proto_enabled="true", go_proto_percent_session="100")
    assert gp.pick_go_proto_session(db, None) is False
    assert gp.pick_go_proto_session(db, "") is False
    assert gp.pick_go_proto_session(db, "   ") is False
    assert gp.pick_go_proto_session(db, "sess-alpha") is True


def test_session_slice_percent_overrides_global(db):
    _set(db, go_proto_enabled="true", go_proto_percent="100",
         go_proto_percent_session="0")
    assert gp.pick_go_proto_session(db, "sess-alpha") is False
    _set(db, go_proto_enabled="true", go_proto_percent="0",
         go_proto_percent_session="100")
    assert gp.pick_go_proto_session(db, "sess-alpha") is True


def test_session_slice_percent_invalid_falls_back_to_global(db):
    _set(db, go_proto_enabled="true", go_proto_percent="100")
    db.add(base_models.SystemConfig(
        key="go_proto_percent_session", value="abc"))
    db.commit()
    store.invalidate()
    assert gp.go_proto_percent(db, "session") == 100
    assert gp.pick_go_proto_session(db, "sess-alpha") is True


def test_session_rollback_switch_off(db):
    _set(db, go_proto_enabled="false", go_proto_percent_session="100")
    assert gp.pick_go_proto_session(db, "sess-alpha") is False


def test_session_bucket_boundary_is_exact(db):
    # sess-gamma 桶值 33：比例 33 不进（33 < 33 为假）、34 进
    _set(db, go_proto_enabled="true", go_proto_percent_session="33")
    assert gp.pick_go_proto_session(db, "sess-gamma") is False
    _set(db, go_proto_enabled="true", go_proto_percent_session="34")
    assert gp.pick_go_proto_session(db, "sess-gamma") is True


def test_session_stickiness_stable_and_monotonic(db):
    _set(db, go_proto_enabled="true", go_proto_percent_session="50")
    # 桶 1/33 在线下、94 在线上：同键反复判定恒同侧
    for key, side in (("sess-alpha", True), ("sess-gamma", True),
                      ("sess-beta", False)):
        first = gp.pick_go_proto_session(db, key)
        assert first is side
        for _ in range(5):
            assert gp.pick_go_proto_session(db, key) is first
    # 不同键在 50 档下两边都有（黏性不是全有全无）
    sides = {gp.pick_go_proto_session(db, k) for k in
             ("sess-alpha", "sess-beta", "sess-gamma", "key-002")}
    assert sides == {True, False}


def test_session_allowlist_does_not_participate(db, monkeypatch):
    """用户白名单不参与会话片：percent=0 时白名单用户也恒本地。"""
    called = []
    monkeypatch.setattr(
        gp, "_get_client",
        lambda: _mock_client(lambda r: called.append(1) or
                             httpx.Response(200, content=b"{}")))
    _set(db, go_proto_enabled="true", go_proto_percent_session="0",
         go_proto_allowlist="1",
         go_proto_base_url="http://go:18083")
    # 对照：同配置下用户片（reads）白名单命中是进 Go 的
    assert gp.pick_go_proto(db, "reads", user_id=1) is True
    resp = gp.maybe_forward_session(
        _session_req(), _user(1), db, session_key="sess-alpha",
        kind="playing")
    assert resp is None
    assert called == []


def test_write_config_roundtrip_session_slice(db):
    payload = gp.write_config(
        db, enabled=True, percent=0,
        slice_percents={"session": 45}, allowlist=(),
        base_url="http://go-x:18083")
    db.commit()
    store.invalidate()
    assert payload["percent_by_slice"]["session"] == 45
    assert "session" in gp.WIRED_SLICES


# ---------------------------------------------------------------------------
# maybe_forward_session：守卫与回落分类（逐端点钉住）
# ---------------------------------------------------------------------------

def _patch_go(monkeypatch, handler):
    monkeypatch.setattr(gp, "_get_client",
                        lambda: _mock_client(handler))


def test_maybe_session_guards(db, monkeypatch):
    called = []
    _patch_go(monkeypatch, lambda r: called.append(1) or
              httpx.Response(200, content=b"{}"))
    req = _session_req()
    assert gp.maybe_forward_session(
        None, _user(1), db, session_key="sess-alpha") is None
    assert gp.maybe_forward_session(
        req, None, db, session_key="sess-alpha") is None
    assert gp.maybe_forward_session(
        req, types.SimpleNamespace(), db,
        session_key="sess-alpha") is None
    assert gp.maybe_forward_session(
        req, _user(1), db, session_key=None) is None
    assert gp.maybe_forward_session(
        req, _user(1), db, session_key="") is None
    # 开关关：不打 Go
    assert gp.maybe_forward_session(
        req, _user(1), db, session_key="sess-alpha") is None
    assert called == []
    # 全开：转发
    _set(db, go_proto_enabled="true", go_proto_percent_session="100",
         go_proto_base_url="http://go:18083")
    resp = gp.maybe_forward_session(
        req, _user(1), db, session_key="sess-alpha", kind="playing")
    assert resp is not None and resp.status_code == 200
    assert called == [1]


def test_session_forward_raw_body_byte_fidelity(db, monkeypatch):
    """转发逐字节：原始 body（含客户端原始 PlaySessionId）原样
    到达 Go——归一化由 Go 侧 S4 同口径完成，cedar 不重序列化。"""
    seen = {}

    def handler(request):
        seen["body"] = request.content
        seen["url"] = str(request.url)
        return httpx.Response(200, content=b'{"success":true}',
                              headers={"Content-Type":
                                       "application/json"})

    _patch_go(monkeypatch, handler)
    _set(db, go_proto_enabled="true", go_proto_percent_session="100",
         go_proto_base_url="http://go:18083")
    raw = b'{"PlaySessionId":"sess-alpha","ItemId":"abc","PositionTicks":5}'
    req = _request(headers={"X-Emby-Token": "tok"}, body=raw)
    resp = gp.maybe_forward_session(
        req, _user(1), db, session_key="sess-alpha", kind="playing")
    assert resp is not None and resp.status_code == 200
    assert seen["body"] == raw
    assert seen["url"] == "http://go:18083/emby/Sessions/Playing"


def test_progress_fallback_two_state(db, monkeypatch):
    """Progress（幂等高频上报）：传输失败与 Go 5xx 一律回落
    （返回 None），含已派发后失败——与 Playing 的三态不同。"""
    _set(db, go_proto_enabled="true", go_proto_percent_session="100",
         go_proto_base_url="http://go:18083")
    req = _session_req(path="/emby/Sessions/Playing/Progress")

    def go_forward(handler):
        _patch_go(monkeypatch, handler)
        return gp.maybe_forward_session(
            req, _user(1), db, session_key="sess-alpha",
            kind="progress")

    before_t = gp.counters()["fallback_transport"]
    before_5 = gp.counters()["fallback_5xx"]

    def _connect(request):
        raise httpx.ConnectError("refused", request=request)
    assert go_forward(_connect) is None

    def _read_timeout(request):
        raise httpx.ReadTimeout("slow", request=request)
    # 已派发结果未知也回落：Progress 同键覆盖、客户端持续重报
    assert go_forward(_read_timeout) is None

    assert go_forward(lambda r: httpx.Response(500, content=b"x")) is None
    assert gp.counters()["fallback_transport"] == before_t + 2
    assert gp.counters()["fallback_5xx"] == before_5 + 1

    # 4xx 权威透传、2xx 原样透传
    resp = go_forward(lambda r: httpx.Response(
        403, content=b'{"detail":"blocked"}',
        headers={"Content-Type": "application/json"}))
    assert resp is not None and resp.status_code == 403
    assert _collect(resp) == b'{"detail":"blocked"}'
    resp = go_forward(lambda r: httpx.Response(
        200, content=b'{"success":true}',
        headers={"Content-Type": "application/json"}))
    assert resp is not None and resp.status_code == 200


@pytest.mark.parametrize("kind", ["playing", "stopped", "stop"])
def test_write_kinds_three_state(db, monkeypatch, kind):
    """Playing/Stopped/停播（写类材质事件）：仅未派发可回落；
    已派发结果未知（派发后传输失败、Go 5xx）回 502 不重发。"""
    _set(db, go_proto_enabled="true", go_proto_percent_session="100",
         go_proto_base_url="http://go:18083")
    path = {"playing": "/emby/Sessions/Playing",
            "stopped": "/emby/Sessions/Playing/Stopped",
            "stop": "/emby/Sessions/sess-alpha"}[kind]
    method = "DELETE" if kind == "stop" else "POST"
    req = _session_req(path=path, method=method)

    def go_forward(handler):
        _patch_go(monkeypatch, handler)
        return gp.maybe_forward_session(
            req, _user(1), db, session_key="sess-alpha", kind=kind)

    def _connect(request):
        raise httpx.ConnectError("refused", request=request)
    assert go_forward(_connect) is None

    def _pool(request):
        raise httpx.PoolTimeout("pool", request=request)
    assert go_forward(_pool) is None

    before = gp.counters()["dispatched_unknown"]

    def _read_timeout(request):
        raise httpx.ReadTimeout("slow", request=request)
    resp = go_forward(_read_timeout)
    assert resp is not None and resp.status_code == 502
    assert resp.body == b'{"detail":"Bad Gateway"}'

    resp = go_forward(lambda r: httpx.Response(500, content=b"x"))
    assert resp is not None and resp.status_code == 502
    assert gp.counters()["dispatched_unknown"] == before + 2

    # 4xx 权威透传
    resp = go_forward(lambda r: httpx.Response(
        404, content=b'{"detail":"not found"}',
        headers={"Content-Type": "application/json"}))
    assert resp is not None and resp.status_code == 404


def test_maybe_session_stickiness_at_50(db, monkeypatch):
    """50 档：桶内键全程转发、桶外键全程本地，三种 kind 一致。"""
    called = []
    _patch_go(monkeypatch, lambda r: called.append(str(r.url)) or
              httpx.Response(200, content=b"{}"))
    _set(db, go_proto_enabled="true", go_proto_percent_session="50",
         go_proto_base_url="http://go:18083")
    for kind in ("playing", "progress", "stopped"):
        resp = gp.maybe_forward_session(
            _session_req(), _user(1), db, session_key="sess-alpha",
            kind=kind)
        assert resp is not None, kind
        resp = gp.maybe_forward_session(
            _session_req(), _user(1), db, session_key="sess-beta",
            kind=kind)
        assert resp is None, kind
    assert len(called) == 3


# ---------------------------------------------------------------------------
# 真 router 端点矩阵（install_session_routes 后的生产形态）
# ---------------------------------------------------------------------------

def _installed_router():
    from backend.emby_server import api as emby_api
    from backend.emby_server import session_routes

    router = emby_api.emby_router
    already = any(
        getattr(r, "path", "") in session_routes.REPORT_PATHS
        and getattr(getattr(r, "endpoint", None), "__name__", "")
        == "report"
        for r in router.routes)
    if not already:
        session_routes.install_session_routes(router)
    return router


@pytest.fixture()
def wired(db, db_factory, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import backend.database as database
    from backend.database import get_db
    from backend.emby_server import compat_routes  # noqa: F401 注册路由
    from backend.emby_server.auth import get_emby_user

    monkeypatch.setattr(database, "SessionLocal", db_factory)
    router = _installed_router()
    user = base_models.WebUser(
        username="g4user", password_hash="x", is_active=True,
        is_staff=True)
    db.add(user)
    lib = em.Library(guid="g4libguid", name="g4库",
                     collection_type="movies", is_enabled=True)
    db.add(lib)
    db.flush()
    item = em.MediaItem(
        guid="g4itemguid00000000000000000000", library_id=lib.id,
        item_type="movie", name="G4 Movie", file_path="/tmp/g4.mp4",
        container="mp4", sort_name="G4 Movie",
        duration_ticks=600_000_000)
    db.add(item)
    db.commit()
    db.refresh(user)

    hits = []

    def handler(request):
        hits.append((request.method, request.url.path))
        return httpx.Response(
            200, content=b"GO-PROTO",
            headers={"Content-Type": "text/plain"})

    monkeypatch.setattr(gp, "_get_client",
                        lambda: _mock_client(handler))
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_emby_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app, raise_server_exceptions=False)
    return types.SimpleNamespace(
        client=client, hits=hits, user=user, item=item, db=db)


def _report(client, key, item_guid, suffix=""):
    return client.post(
        f"/emby/Sessions/Playing{suffix}",
        headers={"X-Emby-Token": "t"},
        json={"ItemId": item_guid, "PlaySessionId": key,
              "PositionTicks": 1000})


def test_router_default_off_zero_behavior_change(wired):
    c = wired.client
    r = _report(c, "sess-alpha", wired.item.guid)
    assert r.status_code == 200 and r.content != b"GO-PROTO"
    assert wired.hits == []
    rows = wired.db.query(em.PlaybackSession).filter(
        em.PlaybackSession.session_key == "sess-alpha").all()
    assert len(rows) == 1  # 本地落行与开关关时一致
    r = _report(c, "sess-alpha", wired.item.guid, "/Progress")
    assert r.status_code == 200 and r.content != b"GO-PROTO"
    r = _report(c, "sess-alpha", wired.item.guid, "/Stopped")
    assert r.status_code == 200 and r.content != b"GO-PROTO"
    r = c.delete("/emby/Sessions/sess-alpha",
                 headers={"X-Emby-Token": "t"})
    assert r.status_code == 200 and r.json().get("success") is True
    assert wired.hits == []


def test_router_session_100_full_sequence_same_side(wired):
    _set(wired.db, go_proto_enabled="true",
         go_proto_percent_session="100",
         go_proto_base_url="http://go:18083")
    c = wired.client
    for suffix in ("", "/Progress", "/Stopped"):
        r = _report(c, "sess-beta", wired.item.guid, suffix)
        assert r.status_code == 200 and r.content == b"GO-PROTO", suffix
    r = c.delete("/emby/Sessions/sess-beta",
                 headers={"X-Emby-Token": "t"})
    assert r.status_code == 200 and r.content == b"GO-PROTO"
    # 裸路径形态同侧
    r = c.post("/Sessions/Playing", headers={"X-Emby-Token": "t"},
               json={"ItemId": wired.item.guid,
                     "PlaySessionId": "sess-beta"})
    assert r.status_code == 200 and r.content == b"GO-PROTO"
    assert wired.hits == [
        ("POST", "/emby/Sessions/Playing"),
        ("POST", "/emby/Sessions/Playing/Progress"),
        ("POST", "/emby/Sessions/Playing/Stopped"),
        ("DELETE", "/emby/Sessions/sess-beta"),
        ("POST", "/Sessions/Playing"),
    ]
    # 全程走 Go 时本地不落行（没有双写）
    rows = wired.db.query(em.PlaybackSession).filter(
        em.PlaybackSession.session_key == "sess-beta").all()
    assert rows == []


def test_router_session_50_stickiness_across_sequence(wired):
    _set(wired.db, go_proto_enabled="true",
         go_proto_percent_session="50",
         go_proto_base_url="http://go:18083")
    c = wired.client
    # sess-alpha 桶 1 < 50：整段序列同侧走 Go
    for suffix in ("", "/Progress", "/Stopped"):
        r = _report(c, "sess-alpha", wired.item.guid, suffix)
        assert r.status_code == 200 and r.content == b"GO-PROTO", suffix
    # sess-beta 桶 94 ≥ 50：整段序列同侧走本地
    for suffix in ("", "/Progress", "/Stopped"):
        r = _report(c, "sess-beta", wired.item.guid, suffix)
        assert r.status_code == 200 and r.content != b"GO-PROTO", suffix
    rows = wired.db.query(em.PlaybackSession).filter(
        em.PlaybackSession.session_key == "sess-beta").all()
    assert len(rows) == 1  # 本地侧正常落行
    assert [h[1] for h in wired.hits] == [
        "/emby/Sessions/Playing",
        "/emby/Sessions/Playing/Progress",
        "/emby/Sessions/Playing/Stopped",
    ]


def test_router_unwired_s4_endpoints_stay_local(wired):
    """无会话键可凭的 S4 端点不接线：会话片 100% 时列表/
    Capabilities/Logout 仍走 Python（mock 零命中）。"""
    _set(wired.db, go_proto_enabled="true",
         go_proto_percent_session="100",
         go_proto_base_url="http://go:18083")
    c = wired.client
    hdr = {"X-Emby-Token": "t"}
    r = c.get("/emby/Sessions", headers=hdr)
    assert r.status_code == 200 and r.content != b"GO-PROTO"
    assert isinstance(r.json(), list)
    r = c.post("/emby/Sessions/Capabilities", headers=hdr, json={})
    assert r.status_code == 200 and r.json().get("success") is True
    r = c.post("/emby/Sessions/Capabilities/Full", headers=hdr, json={})
    assert r.status_code == 200 and r.json().get("success") is True
    r = c.post("/emby/Sessions/Logout", headers=hdr)
    assert r.status_code == 200 and r.json().get("success") is True
    assert wired.hits == []


def test_router_other_slices_do_not_leak_into_session(wired):
    """只开 reads/writes/static：会话面仍走本地（片互不误伤）。"""
    _set(wired.db, go_proto_enabled="true",
         go_proto_percent_reads="100", go_proto_percent_writes="100",
         go_proto_percent_static="100",
         go_proto_base_url="http://go:18083")
    c = wired.client
    r = _report(c, "sess-alpha", wired.item.guid)
    assert r.status_code == 200 and r.content != b"GO-PROTO"
    r = c.delete("/emby/Sessions/sess-alpha",
                 headers={"X-Emby-Token": "t"})
    assert r.status_code == 200 and r.content != b"GO-PROTO"
    assert wired.hits == []
