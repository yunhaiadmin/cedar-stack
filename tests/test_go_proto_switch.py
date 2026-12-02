# -*- coding: utf-8 -*-
"""Go 协议面灰度开关接线（迁移第 5 步灰度接线 G2：static＋reads 两片）。

钉死口径：
- 无行＝全关（默认关是迁移的一键回滚点，不许漂移成默认开）；
- 分桶与 Go 侧 internal/proto/gray.go 同数学、同向量（向量取自
  Go 侧 proto_test.go，由 Python hashlib 独立算出互证）；
- static 片按逻辑路径（去 /emby 前缀）分桶、白名单不参与；
  reads 片按 user_id 分桶、白名单优先于比例、匿名恒不进；
- 片级 percent 键优先于全局（片键非法时回全局，gray.go 同口径）；
- 回滚＝只改 go_proto_enabled 一个键即全量回 Python；
- 转发：原始 path＋query 逐字节带上，头按名单带、名单外不带；
  Go 2xx/3xx/4xx 原样透传（4xx 是权威错误不回落），传输失败
  与 5xx 回 None 落回 Python 本地组装；HEAD 不做特殊处理
  （按方法原样转发，Go 的 405 作为 4xx 权威透传，DV-37 口径）。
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


def _request(path="/emby/System/Info", query=b"", headers=None,
             method="GET"):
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
    return Request(scope)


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
# 分桶向量（与 Go 侧 internal/proto/proto_test.go 互证）
# ---------------------------------------------------------------------------

def test_bucket_vectors_match_go():
    assert gp.bucket_for_path("/System/Info") == 50
    assert gp.bucket_for_path("/System/Ping") == 70
    assert gp.bucket_for_user("static", 1) == 65
    assert gp.bucket_for_user("reads", 1) == 16
    assert gp.bucket_for_user("auth", 42) == 64


def test_logical_path_strips_emby_prefix():
    assert gp.logical_path_of(_request("/emby/System/Info")) == "/System/Info"
    assert gp.logical_path_of(_request("/System/Info")) == "/System/Info"
    assert gp.logical_path_of(_request("/emby")) == "/emby"


# ---------------------------------------------------------------------------
# 开关判定
# ---------------------------------------------------------------------------

def test_default_off_without_rows(db):
    assert gp.go_proto_enabled(db) is False
    assert gp.pick_go_proto(db, "static",
                            logical_path="/System/Info") is False
    assert gp.pick_go_proto(db, "reads", user_id=1) is False
    ok, base = gp.go_proto_route(db, "reads", user_id=1)
    assert ok is False
    assert base == gp.GO_PROTO_BASE_URL_DEFAULT


def test_percent_zero_stays_off(db):
    _set(db, go_proto_enabled="true", go_proto_percent="0")
    assert gp.pick_go_proto(db, "reads", user_id=1) is False
    assert gp.pick_go_proto(db, "static",
                            logical_path="/System/Info") is False


def test_allowlist_user_hit_beats_percent_zero_reads(db):
    _set(db, go_proto_enabled="true", go_proto_percent="0",
         go_proto_allowlist="7, 9")
    assert gp.pick_go_proto(db, "reads", user_id=7) is True
    assert gp.pick_go_proto(db, "reads", user_id=8) is False


def test_allowlist_does_not_apply_to_static(db):
    # gray.go AllowsPath 同口径：静态片只有路径分桶，白名单不参与
    _set(db, go_proto_enabled="true", go_proto_percent="0",
         go_proto_allowlist="7")
    assert gp.pick_go_proto(db, "static",
                            logical_path="/System/Info") is False


def test_rollback_switch_off_overrides_allowlist(db):
    _set(db, go_proto_enabled="false", go_proto_percent="100",
         go_proto_allowlist="7")
    assert gp.pick_go_proto(db, "reads", user_id=7) is False
    assert gp.pick_go_proto(db, "static",
                            logical_path="/System/Info") is False


def test_reads_anonymous_never_picked(db):
    _set(db, go_proto_enabled="true", go_proto_percent="100")
    assert gp.pick_go_proto(db, "reads", user_id=None) is False


def test_static_path_bucketing(db):
    _set(db, go_proto_enabled="true", go_proto_percent_static="60")
    # /System/Info 桶 50 < 60 进；/System/Ping 桶 70 不进
    assert gp.pick_go_proto(db, "static",
                            logical_path="/System/Info") is True
    assert gp.pick_go_proto(db, "static",
                            logical_path="/System/Ping") is False
    _set(db, go_proto_enabled="true", go_proto_percent_static="50")
    assert gp.pick_go_proto(db, "static",
                            logical_path="/System/Info") is False


def test_slice_percent_overrides_global(db):
    _set(db, go_proto_enabled="true", go_proto_percent="100",
         go_proto_percent_static="0", go_proto_percent_reads="0")
    assert gp.pick_go_proto(db, "static",
                            logical_path="/System/Info") is False
    assert gp.pick_go_proto(db, "reads", user_id=1) is False
    _set(db, go_proto_enabled="true", go_proto_percent="0",
         go_proto_percent_reads="100")
    assert gp.pick_go_proto(db, "reads", user_id=1) is True
    # static 片键未配 → 回全局 0
    assert gp.pick_go_proto(db, "static",
                            logical_path="/System/Info") is False


def test_slice_percent_invalid_falls_back_to_global(db):
    _set(db, go_proto_enabled="true", go_proto_percent="100")
    # 直接写一行非法片键（绕过家族校验，模拟脏数据）：回全局口径
    from backend import models as _m
    db.add(_m.SystemConfig(key="go_proto_percent_reads", value="abc"))
    db.commit()
    store.invalidate()
    assert gp.go_proto_percent(db, "reads") == 100
    assert gp.pick_go_proto(db, "reads", user_id=1) is True


def test_reads_bucket_stable_and_monotonic(db):
    _set(db, go_proto_enabled="true", go_proto_percent_reads="50")
    for uid in (1, 2, 3, 42, 1000):
        first = gp.pick_go_proto(db, "reads", user_id=uid)
        for _ in range(3):
            assert gp.pick_go_proto(db, "reads", user_id=uid) is first
        assert first is (gp.bucket_for_user("reads", uid) < 50)
    hits = sum(1 for uid in range(1, 401)
               if gp.pick_go_proto(db, "reads", user_id=uid))
    assert 120 < hits < 280  # 50% 分桶不该严重倾斜


def test_write_config_roundtrip_and_validation(db):
    payload = gp.write_config(
        db, enabled=True, percent=25,
        slice_percents={"static": 10, "reads": 30},
        allowlist=(1, 2), base_url="http://go-x:18083")
    db.commit()
    store.invalidate()
    assert payload["enabled"] is True
    assert payload["percent"] == 25
    assert payload["percent_by_slice"]["static"] == 10
    assert payload["percent_by_slice"]["reads"] == 30
    assert payload["allowlist"] == [1, 2]
    assert payload["base_url"] == "http://go-x:18083"
    with pytest.raises(ValueError):
        gp.write_config(db, enabled=True, percent=101)


# ---------------------------------------------------------------------------
# 转发
# ---------------------------------------------------------------------------

def test_forward_json_passthrough_and_headers():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        return httpx.Response(
            200, content=b'{"Id":"x","ServerName":"Go"}',
            headers={"Content-Type": "application/json",
                     "ETag": '"abc"'})

    req = _request(
        "/emby/System/Info", b"a=1&a=2",
        headers={"X-Emby-Token": "tok123", "Accept": "application/json",
                 "Host": "cdn.example.com", "Cookie": "secret=1",
                 "X-Custom": "nope"})
    resp = gp.forward_proto(req, base_url="http://go:18083",
                            slice_="static",
                            client=_mock_client(handler))
    assert resp is not None
    assert resp.status_code == 200
    assert _collect(resp) == b'{"Id":"x","ServerName":"Go"}'
    assert resp.headers["etag"] == '"abc"'
    assert seen["url"] == "http://go:18083/emby/System/Info?a=1&a=2"
    assert seen["headers"].get("x-emby-token") == "tok123"
    assert seen["headers"].get("host") == "cdn.example.com"
    assert "cookie" not in seen["headers"]
    assert "x-custom" not in seen["headers"]


def test_forward_4xx_is_authoritative_no_fallback():
    def handler(request):
        return httpx.Response(404, content=b'{"detail":"Item not found"}',
                              headers={"Content-Type": "application/json"})

    resp = gp.forward_proto(_request("/emby/Items/nope/Similar"),
                            base_url="http://go:18083", slice_="reads",
                            client=_mock_client(handler))
    assert resp is not None
    assert resp.status_code == 404
    assert _collect(resp) == b'{"detail":"Item not found"}'


def test_forward_5xx_falls_back():
    before = gp.counters()["fallback_5xx"]

    def handler(request):
        return httpx.Response(500, content=b"boom")

    resp = gp.forward_proto(_request("/emby/Genres"),
                            base_url="http://go:18083", slice_="reads",
                            client=_mock_client(handler))
    assert resp is None
    assert gp.counters()["fallback_5xx"] == before + 1


def test_forward_transport_error_falls_back():
    before = gp.counters()["fallback_transport"]

    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    resp = gp.forward_proto(_request("/emby/Genres"),
                            base_url="http://go:18083", slice_="reads",
                            client=_mock_client(handler))
    assert resp is None
    assert gp.counters()["fallback_transport"] == before + 1


def test_forward_head_no_special_handling():
    """DV-37 口径：HEAD 按方法原样转发，Go 回的 405 是 4xx 权威
    透传、不回落、不在接线层另起 HEAD 口径。"""
    seen = {}

    def handler(request):
        seen["method"] = request.method
        return httpx.Response(405, content=b"",
                              headers={"Content-Type": "application/json"})

    req = _request("/emby/System/Info", method="HEAD")
    resp = gp.forward_proto(req, base_url="http://go:18083",
                            slice_="static",
                            client=_mock_client(handler))
    assert seen["method"] == "HEAD"
    assert resp is not None
    assert resp.status_code == 405


def test_forward_post_ping_empty_body():
    seen = {}

    def handler(request):
        seen["method"] = request.method
        seen["body"] = request.content
        return httpx.Response(200, content=b"Emby Server",
                              headers={"Content-Type": "text/plain"})

    req = _request("/emby/System/Ping", method="POST",
                   headers={"Content-Length": "0"})
    resp = gp.forward_proto(req, base_url="http://go:18083",
                            slice_="static",
                            client=_mock_client(handler))
    assert resp is not None
    assert seen["method"] == "POST"
    assert seen["body"] == b""
    assert _collect(resp) == b"Emby Server"


# ---------------------------------------------------------------------------
# maybe_forward 与 handler 接线
# ---------------------------------------------------------------------------

def test_maybe_forward_reads_guards(db, monkeypatch):
    called = []
    monkeypatch.setattr(
        gp, "_get_client",
        lambda: _mock_client(lambda r: called.append(1) or
                             httpx.Response(200, content=b"{}")))
    req = _request("/emby/Genres")
    # 请求/用户缺失恒不转发
    assert gp.maybe_forward_reads(None, _user(1), db) is None
    assert gp.maybe_forward_reads(req, None, db) is None
    # 开关关：不打 Go
    assert gp.maybe_forward_reads(req, _user(1), db) is None
    assert called == []
    # 开关开＋白名单：转发成功
    _set(db, go_proto_enabled="true", go_proto_allowlist="1",
         go_proto_base_url="http://go:18083")
    resp = gp.maybe_forward_reads(req, _user(1), db)
    assert resp is not None and resp.status_code == 200
    assert called == [1]
    # 非白名单用户＋比例 0：不打 Go（鉴权失败/未命中不转发）
    assert gp.maybe_forward_reads(req, _user(2), db) is None
    assert called == [1]


def test_maybe_forward_static_percent_zero_all_stay(db, monkeypatch):
    called = []
    monkeypatch.setattr(
        gp, "_get_client",
        lambda: _mock_client(lambda r: called.append(1) or
                             httpx.Response(200, content=b"{}")))
    _set(db, go_proto_enabled="true", go_proto_percent="0",
         go_proto_percent_static="0",
         go_proto_base_url="http://go:18083")
    for path in ("/emby/System/Info", "/emby/System/Ping",
                 "/emby/Genres"):
        assert gp.maybe_forward_static(_request(path), db) is None
    assert called == []


def test_maybe_forward_static_without_db(db, db_factory, monkeypatch):
    """静态面无 db 参数的 handler：maybe_forward_static(db=None)
    自开短会话读配置（SessionLocal 被替到测试库）。"""
    import backend.database as database

    monkeypatch.setattr(database, "SessionLocal", db_factory)
    monkeypatch.setattr(
        gp, "_get_client",
        lambda: _mock_client(lambda r: httpx.Response(
            200, content=b"go", headers={"Content-Type": "text/plain"})))
    _set(db, go_proto_enabled="true", go_proto_percent_static="100",
         go_proto_base_url="http://go:18083")
    resp = gp.maybe_forward_static(_request("/emby/System/Ping"), None)
    assert resp is not None and resp.status_code == 200
    assert _collect(resp) == b"go"


def test_handler_wiring_static_system_info(db, monkeypatch):
    from backend.emby_server import api

    monkeypatch.setattr(
        gp, "_get_client",
        lambda: _mock_client(lambda r: httpx.Response(
            200, content=b'{"Id":"go","ServerName":"Go"}',
            headers={"Content-Type": "application/json"})))
    req = _request("/emby/System/Info")
    # 开关关：本地组装（dict）
    local = api.system_info(req, db)
    assert isinstance(local, dict) and local["ServerName"]
    # 静态片 100%：同一 handler 返回 Go 的响应
    _set(db, go_proto_enabled="true", go_proto_percent_static="100",
         go_proto_base_url="http://go:18083")
    fwd = api.system_info(req, db)
    assert not isinstance(fwd, dict)
    assert fwd.status_code == 200
    assert _collect(fwd) == b'{"Id":"go","ServerName":"Go"}'


def test_handler_wiring_reads_genres_and_static_livetv(
        db, db_factory, monkeypatch):
    import backend.database as database
    from backend.emby_server import compat_routes

    monkeypatch.setattr(database, "SessionLocal", db_factory)
    monkeypatch.setattr(
        gp, "_get_client",
        lambda: _mock_client(lambda r: httpx.Response(
            200, content=b'{"Items":[],"TotalRecordCount":0}',
            headers={"Content-Type": "application/json"})))
    # 开关关：本地组装
    local = compat_routes.genres_list(user=_user(1), db=db,
                                      request=_request("/emby/Genres"))
    assert isinstance(local, dict)
    local_tv = compat_routes.livetv_channels(
        request=_request("/emby/LiveTV/Channels"))
    assert isinstance(local_tv, dict)
    # reads 白名单命中 → Go；static 100% → Go（livetv 无 db 参数）
    _set(db, go_proto_enabled="true", go_proto_allowlist="1",
         go_proto_percent_static="100",
         go_proto_base_url="http://go:18083")
    fwd = compat_routes.genres_list(user=_user(1), db=db,
                                    request=_request("/emby/Genres"))
    assert not isinstance(fwd, dict) and fwd.status_code == 200
    fwd_tv = compat_routes.livetv_channels(
        request=_request("/emby/LiveTV/Channels"))
    assert not isinstance(fwd_tv, dict) and fwd_tv.status_code == 200
    # 非白名单用户：reads 留本地
    stay = compat_routes.genres_list(user=_user(2), db=db,
                                     request=_request("/emby/Genres"))
    assert isinstance(stay, dict)
    # 旧式直接调用（无 request）：恒走本地、签名兼容
    direct = compat_routes.genres_list(user=_user(1), db=db)
    assert isinstance(direct, dict)


def test_fastapi_injects_request_and_routes(db, db_factory, monkeypatch):
    """后加的 request: Request = None 必须被 FastAPI 正常注入；
    用真 router 组最小 app 验证 static/reads 两片在共享
    emby_router 上生效（EM 与 EA 共用同一 router 与 handler，
    接线随共享包导入在两进程同时生效）。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import backend.database as database
    from backend.database import get_db

    # 无 db 参数的静态面 handler 经 SessionLocal 读配置：替到测试库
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

    # 开关关：本地响应（Ping 是纯文本、Genres 是 JSON）
    resp = client.get("/emby/System/Ping")
    assert resp.status_code == 200 and resp.content == b"Emby Server"
    resp = client.get("/emby/Genres", headers={"X-Emby-Token": "t"})
    assert resp.status_code == 200 and resp.content != b"GO-PROTO"

    _set(db, go_proto_enabled="true", go_proto_percent_static="100",
         go_proto_percent_reads="100",
         go_proto_base_url="http://go:18083")
    # static：带 /emby 前缀与裸路径都走 Go
    resp = client.get("/emby/System/Ping")
    assert resp.status_code == 200 and resp.content == b"GO-PROTO"
    resp = client.get("/System/Ping")
    assert resp.status_code == 200 and resp.content == b"GO-PROTO"
    # reads：走 Go
    resp = client.get("/emby/Genres", headers={"X-Emby-Token": "t"})
    assert resp.status_code == 200 and resp.content == b"GO-PROTO"
    # writes 面不在本片：POST Policy 仍走本地（不被转发）
    resp = client.post("/emby/Users/1/Policy",
                       headers={"X-Emby-Token": "t"})
    assert resp.status_code == 200 and resp.content != b"GO-PROTO"
