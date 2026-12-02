# -*- coding: utf-8 -*-
"""Go 协议面灰度开关接线（迁移第 5 步灰度接线 G3：writes 写片）。

钉死口径（protocol-spec §5 写片回落分级，与读片不同）：
- writes 判定与 reads 同构：按 user_id 分桶、白名单优先于比例、
  片级 percent 键优先于全局（片键非法回全局）、匿名恒不进、
  总开关关＝全量回 Python；
- 转发只有「未派发」可回落（连接失败/连接超时/连接池超时/
  本地构造失败/体不可读 → 返回 None 走 Python 本地组装）；
- 已派发结果未知（派发后传输失败、Go 5xx）**不重发、不回落**：
  回 502 {"detail":"Bad Gateway"}＋outcome=dispatched_unknown
  打点，待对账；
- 2xx/3xx/4xx 原样透传（4xx 是 Go 的权威错误）；请求体逐字节
  转发（Starlette 已缓存的 body）。
"""
import asyncio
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


def _request(path="/emby/Users/1/FavoriteItems/abc", query=b"",
             headers=None, method="POST", body=None):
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


# ---------------------------------------------------------------------------
# 分桶向量与判定（与 reads 同数学，向量由 hashlib 独立算出）
# ---------------------------------------------------------------------------

def test_writes_bucket_vector():
    assert gp.bucket_for_user("writes", 1) == 36
    assert gp.bucket_for_user("writes", 42) == 24


def test_writes_default_off_without_rows(db):
    assert gp.pick_go_proto(db, "writes", user_id=1) is False
    ok, base = gp.go_proto_route(db, "writes", user_id=1)
    assert ok is False
    assert base == gp.GO_PROTO_BASE_URL_DEFAULT


def test_writes_allowlist_hit_beats_percent_zero(db):
    _set(db, go_proto_enabled="true", go_proto_percent="0",
         go_proto_allowlist="7, 9")
    assert gp.pick_go_proto(db, "writes", user_id=7) is True
    assert gp.pick_go_proto(db, "writes", user_id=8) is False


def test_writes_slice_percent_overrides_global(db):
    _set(db, go_proto_enabled="true", go_proto_percent="100",
         go_proto_percent_writes="0")
    assert gp.pick_go_proto(db, "writes", user_id=1) is False
    # reads 不受 writes 片键影响（仍走全局 100）
    assert gp.pick_go_proto(db, "reads", user_id=1) is True
    _set(db, go_proto_enabled="true", go_proto_percent="0",
         go_proto_percent_writes="100")
    assert gp.pick_go_proto(db, "writes", user_id=1) is True
    assert gp.pick_go_proto(db, "reads", user_id=1) is False


def test_writes_slice_percent_invalid_falls_back_to_global(db):
    _set(db, go_proto_enabled="true", go_proto_percent="100")
    from backend import models as _m
    db.add(_m.SystemConfig(key="go_proto_percent_writes", value="abc"))
    db.commit()
    store.invalidate()
    assert gp.go_proto_percent(db, "writes") == 100
    assert gp.pick_go_proto(db, "writes", user_id=1) is True


def test_writes_anonymous_never_picked(db):
    _set(db, go_proto_enabled="true", go_proto_percent_writes="100")
    assert gp.pick_go_proto(db, "writes", user_id=None) is False


def test_writes_rollback_switch_off_overrides_allowlist(db):
    _set(db, go_proto_enabled="false", go_proto_percent_writes="100",
         go_proto_allowlist="7")
    assert gp.pick_go_proto(db, "writes", user_id=7) is False


def test_writes_bucket_stable_and_monotonic(db):
    _set(db, go_proto_enabled="true", go_proto_percent_writes="50")
    for uid in (1, 2, 3, 42, 1000):
        first = gp.pick_go_proto(db, "writes", user_id=uid)
        for _ in range(3):
            assert gp.pick_go_proto(db, "writes", user_id=uid) is first
        assert first is (gp.bucket_for_user("writes", uid) < 50)


def test_write_config_roundtrip_writes_slice(db):
    payload = gp.write_config(
        db, enabled=True, percent=0,
        slice_percents={"writes": 45}, allowlist=(3,),
        base_url="http://go-x:18083")
    db.commit()
    store.invalidate()
    assert payload["percent_by_slice"]["writes"] == 45
    assert gp.pick_go_proto(db, "writes", user_id=3) is True


# ---------------------------------------------------------------------------
# 写面转发三态
# ---------------------------------------------------------------------------

def test_writes_forward_2xx_passthrough_with_body():
    seen = {}

    def handler(request):
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["body"] = request.content
        return httpx.Response(
            200, content=b'{"IsFavorite":true}',
            headers={"Content-Type": "application/json"})

    req = _request(headers={"X-Emby-Token": "tok123",
                            "Content-Type": "application/json"},
                   body=b'{"mark":true}')
    resp = gp.forward_proto_writes(req, base_url="http://go:18083",
                                   client=_mock_client(handler))
    assert resp is not None
    assert resp.status_code == 200
    assert _collect(resp) == b'{"IsFavorite":true}'
    assert seen["method"] == "POST"
    assert seen["url"] == "http://go:18083/emby/Users/1/FavoriteItems/abc"
    assert seen["body"] == b'{"mark":true}'


def test_writes_forward_4xx_is_authoritative():
    def handler(request):
        return httpx.Response(403, content=b'{"detail":"forbidden"}',
                              headers={"Content-Type": "application/json"})

    resp = gp.forward_proto_writes(
        _request(headers={"Content-Length": "0"}),
        base_url="http://go:18083", client=_mock_client(handler))
    assert resp is not None
    assert resp.status_code == 403
    assert _collect(resp) == b'{"detail":"forbidden"}'


def test_writes_forward_5xx_is_dispatched_unknown_502():
    before = gp.counters()["dispatched_unknown"]

    def handler(request):
        return httpx.Response(500, content=b"boom")

    resp = gp.forward_proto_writes(
        _request(headers={"Content-Length": "0"}),
        base_url="http://go:18083", client=_mock_client(handler))
    # 不是 None（不回落 Python 重跑），而是 502 待对账
    assert resp is not None
    assert resp.status_code == 502
    assert resp.body == b'{"detail":"Bad Gateway"}'
    assert gp.counters()["dispatched_unknown"] == before + 1


def test_writes_forward_connect_error_falls_back():
    before = gp.counters()["fallback_transport"]

    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    resp = gp.forward_proto_writes(
        _request(headers={"Content-Length": "0"}),
        base_url="http://go:18083", client=_mock_client(handler))
    assert resp is None
    assert gp.counters()["fallback_transport"] == before + 1


def test_writes_forward_pool_timeout_falls_back():
    def handler(request):
        raise httpx.PoolTimeout("pool", request=request)

    resp = gp.forward_proto_writes(
        _request(headers={"Content-Length": "0"}),
        base_url="http://go:18083", client=_mock_client(handler))
    assert resp is None


def test_writes_forward_read_timeout_is_dispatched_unknown():
    before = gp.counters()["dispatched_unknown"]

    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    resp = gp.forward_proto_writes(
        _request(headers={"Content-Length": "0"}),
        base_url="http://go:18083", client=_mock_client(handler))
    assert resp is not None
    assert resp.status_code == 502
    assert gp.counters()["dispatched_unknown"] == before + 1


def test_writes_forward_read_error_is_dispatched_unknown():
    def handler(request):
        raise httpx.ReadError("reset", request=request)

    resp = gp.forward_proto_writes(
        _request(headers={"Content-Length": "0"}),
        base_url="http://go:18083", client=_mock_client(handler))
    assert resp is not None
    assert resp.status_code == 502


def test_writes_forward_unreadable_body_falls_back():
    # 声明非空体又未缓存（同步 handler 读不到体）：未派发，回落
    called = []
    req = _request(headers={"Content-Length": "12"})
    resp = gp.forward_proto_writes(
        req, base_url="http://go:18083",
        client=_mock_client(lambda r: called.append(1) or
                            httpx.Response(200, content=b"{}")))
    assert resp is None
    assert called == []


def test_undispatched_classification():
    req = _request(headers={"Content-Length": "0"})
    assert gp._is_undispatched_transport(
        httpx.ConnectError("x", request=req)) is True
    assert gp._is_undispatched_transport(
        httpx.ConnectTimeout("x", request=req)) is True
    assert gp._is_undispatched_transport(
        httpx.PoolTimeout("x", request=req)) is True
    assert gp._is_undispatched_transport(
        httpx.ReadTimeout("x", request=req)) is False
    assert gp._is_undispatched_transport(
        httpx.WriteTimeout("x", request=req)) is False
    assert gp._is_undispatched_transport(
        httpx.ReadError("x", request=req)) is False
    assert gp._is_undispatched_transport(
        httpx.RemoteProtocolError("x", request=req)) is False


# ---------------------------------------------------------------------------
# maybe_forward_writes 与 handler 接线
# ---------------------------------------------------------------------------

def test_maybe_forward_writes_guards(db, monkeypatch):
    called = []
    monkeypatch.setattr(
        gp, "_get_client",
        lambda: _mock_client(lambda r: called.append(1) or
                             httpx.Response(200, content=b"{}")))
    req = _request(headers={"Content-Length": "0"})
    assert gp.maybe_forward_writes(None, _user(1), db) is None
    assert gp.maybe_forward_writes(req, None, db) is None
    # 开关关：不打 Go
    assert gp.maybe_forward_writes(req, _user(1), db) is None
    assert called == []
    # 白名单命中：转发
    _set(db, go_proto_enabled="true", go_proto_allowlist="1",
         go_proto_base_url="http://go:18083")
    resp = gp.maybe_forward_writes(req, _user(1), db)
    assert resp is not None and resp.status_code == 200
    assert called == [1]
    # 非白名单＋比例 0：不打 Go
    assert gp.maybe_forward_writes(req, _user(2), db) is None
    assert called == [1]


def test_handler_wiring_direct_calls(db, db_factory, monkeypatch):
    import backend.database as database
    from backend.emby_server import compat_routes

    # 无 db 参数的 handler 经 SessionLocal 读配置：替到测试库
    monkeypatch.setattr(database, "SessionLocal", db_factory)
    monkeypatch.setattr(
        gp, "_get_client",
        lambda: _mock_client(lambda r: httpx.Response(
            200, content=b"GO-WRITE",
            headers={"Content-Type": "text/plain"})))
    req = _request("/emby/DisplayPreferences/abc", method="GET")
    # 开关关：本地组装
    local = compat_routes.display_prefs_folder(
        pref_id="abc", user=_user(1), request=req)
    assert local == {"Id": "abc", "CustomPrefs": {}}
    # 旧式直接调用（无 request）：恒走本地、签名兼容
    direct = compat_routes.display_prefs_folder(
        pref_id="abc", user=_user(1))
    assert direct == {"Id": "abc", "CustomPrefs": {}}
    # writes 100%：同一 handler 返回 Go 的响应（偏好 GET 属 writes 片）
    _set(db, go_proto_enabled="true", go_proto_percent_writes="100",
         go_proto_base_url="http://go:18083")
    fwd = compat_routes.display_prefs_folder(
        pref_id="abc", user=_user(1), request=req)
    assert not isinstance(fwd, dict) and fwd.status_code == 200
    assert _collect(fwd) == b"GO-WRITE"


def test_fastapi_writes_wiring(db, db_factory, monkeypatch):
    """真 router 最小 app：writes 片在共享 emby_router 上对 S3 写面
    生效（EM/EA 共用同一 router 与 handler，接线随共享包导入在两
    进程同时生效）；未开 writes 时写面恒走本地，reads/static 的
    开关不误伤写面、反之亦然。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import backend.database as database
    from backend.database import get_db

    monkeypatch.setattr(database, "SessionLocal", db_factory)
    from backend.emby_server import api as emby_api
    from backend.emby_server import compat_routes  # noqa: F401 — 注册路由
    from backend.emby_server import media_routes  # noqa: F401 — 注册路由
    from backend.emby_server.auth import get_emby_user

    monkeypatch.setattr(
        gp, "_get_client",
        lambda: _mock_client(lambda r: httpx.Response(
            200, content=b"GO-PROTO",
            headers={"Content-Type": "text/plain"})))
    app = FastAPI()
    app.include_router(emby_api.emby_router)
    rich_user = types.SimpleNamespace(
        id=1, is_staff=False, is_active=True,
        username="u1", emby_username="u1")
    app.dependency_overrides[get_emby_user] = lambda: rich_user
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app, raise_server_exceptions=False)
    hdr = {"X-Emby-Token": "t"}

    # (方法, 路径, 是否带 JSON 体)——带体口径按真实客户端：Policy/
    # 偏好/评分/片段/剧集组带体，路径参数型写端点不带体。
    write_calls = [
        ("POST", "/emby/Users/1/Policy", True),
        ("POST", "/emby/Users/1/FavoriteItems/abc", False),
        ("DELETE", "/emby/Users/1/FavoriteItems/abc", False),
        ("POST", "/emby/Users/1/PlayedItems/abc", False),
        ("DELETE", "/emby/Users/1/PlayedItems/abc", False),
        ("POST", "/emby/Users/1/Items/abc/HideFromResume", False),
        ("GET", "/emby/DisplayPreferences/users", False),
        ("POST", "/emby/DisplayPreferences/users", True),
        ("GET", "/emby/DisplayPreferences/lib1", False),
        ("POST", "/emby/DisplayPreferences/lib1", True),
        ("DELETE", "/emby/Videos/ActiveEncodings", False),
        ("POST", "/emby/Videos/ActiveEncodings/Delete", False),
        ("POST", "/emby/Library/Refresh", False),
        ("POST", "/emby/Items/abc/IntroMarkers", True),
        ("DELETE", "/emby/Items/abc/IntroMarkers/3", False),
        ("POST", "/emby/Items/abc/IntroMarkers/3/suppress", True),
        ("PUT", "/emby/Items/abc/EpisodeGroupSelection", True),
    ]

    def _call(method, path, with_body):
        return client.request(method, path, headers=hdr,
                              json={} if with_body else None)

    # 开关全关：写面全部走本地（状态码各异，但绝不是 Go 的响应）
    for method, path, with_body in write_calls:
        resp = _call(method, path, with_body)
        assert resp.content != b"GO-PROTO", (method, path)
    resp = client.post("/emby/Users/1/Items/abc/Rating", headers=hdr,
                       json={"IsFavorite": True})
    assert resp.content != b"GO-PROTO"

    # 只开 reads/static：写面仍走本地（片互不误伤）
    _set(db, go_proto_enabled="true", go_proto_percent_reads="100",
         go_proto_percent_static="100",
         go_proto_base_url="http://go:18083")
    for method, path, with_body in write_calls:
        resp = _call(method, path, with_body)
        assert resp.content != b"GO-PROTO", (method, path)

    # 开 writes 100%：S3 写面全部走 Go（含裸路径形态）
    _set(db, go_proto_enabled="true", go_proto_percent_writes="100",
         go_proto_base_url="http://go:18083")
    for method, path, with_body in write_calls:
        resp = _call(method, path, with_body)
        assert resp.status_code == 200 and resp.content == b"GO-PROTO", \
            (method, path, resp.status_code)
    resp = client.post("/emby/Users/1/Items/abc/Rating", headers=hdr,
                       json={"IsFavorite": True})
    assert resp.status_code == 200 and resp.content == b"GO-PROTO"
    resp = client.post("/Users/1/Policy", headers=hdr, json={})
    assert resp.status_code == 200 and resp.content == b"GO-PROTO"
    # 非 S3 面不被 writes 误伤：会话面（S4）POST 仍走本地
    resp = client.post("/emby/Sessions/Playing", headers=hdr, json={})
    assert resp.content != b"GO-PROTO"
