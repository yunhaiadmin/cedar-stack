# -*- coding: utf-8 -*-
"""Go 只读接口灰度开关接线（迁移第 2 步后半段·下）。

钉死口径：
- 无行＝全关（默认关是迁移的一键回滚点，不许漂移成默认开）；
- 匿名（user_id=None）恒不进灰度；端点范围门（allowlist_paths）
  非空时只有端点名或路径前缀命中的端点可进；
- 用户白名单优先于比例；比例按 user_id 稳定分桶，同一用户
  恒落同一侧；
- 回滚＝只改 go_readapi_enabled 一个键即全量回 Python；
- 转发：原始 path＋query 逐字节带上，鉴权/条件/Range/转发头
  按名单带、名单外不带；Go 2xx/3xx/4xx 原样透传（4xx 是权威
  错误不回落），传输失败与 5xx 回 None 落回 Python 本地组装。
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
from backend.emby_server import go_readapi as gr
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
    config_service.save_config(db, values, schema="go_readapi",
                               descriptions=gr.DESCRIPTIONS)
    db.commit()
    store.invalidate()


def _user(uid):
    return types.SimpleNamespace(id=uid)


def _request(path="/emby/Items", query=b"", headers=None, method="GET"):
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
# 开关判定
# ---------------------------------------------------------------------------

def test_default_off_without_rows(db):
    assert gr.go_readapi_enabled(db) is False
    assert gr.pick_go_readapi(db, user_id=1, endpoint="items",
                              path="/emby/Items") is False
    ok, base = gr.go_readapi_route(db, user_id=1, endpoint="items",
                                   path="/emby/Items")
    assert ok is False
    assert base == gr.GO_READAPI_BASE_URL_DEFAULT


def test_enabled_but_percent_zero_and_no_allowlist_stays_off(db):
    _set(db, go_readapi_enabled="true", go_readapi_percent="0")
    assert gr.pick_go_readapi(db, user_id=1, endpoint="items",
                              path="/emby/Items") is False


def test_allowlist_user_hit_beats_percent_zero(db):
    _set(db, go_readapi_enabled="true", go_readapi_percent="0",
         go_readapi_allowlist_users="7, 9")
    assert gr.pick_go_readapi(db, user_id=7, endpoint="items",
                              path="/emby/Items") is True
    assert gr.pick_go_readapi(db, user_id=8, endpoint="items",
                              path="/emby/Items") is False


def test_rollback_switch_off_overrides_allowlist(db):
    _set(db, go_readapi_enabled="false", go_readapi_percent="100",
         go_readapi_allowlist_users="7")
    assert gr.pick_go_readapi(db, user_id=7, endpoint="items",
                              path="/emby/Items") is False


def test_anonymous_never_picked(db):
    _set(db, go_readapi_enabled="true", go_readapi_percent="100")
    assert gr.pick_go_readapi(db, user_id=None, endpoint="item_image",
                              path="/emby/Items/x/Images/Primary") is False


def test_path_scope_gate_by_endpoint_name(db):
    _set(db, go_readapi_enabled="true", go_readapi_percent="100",
         go_readapi_allowlist_paths="items,item_image")
    assert gr.pick_go_readapi(db, user_id=3, endpoint="items",
                              path="/emby/Items") is True
    assert gr.pick_go_readapi(db, user_id=3, endpoint="views",
                              path="/emby/Users/3/Views") is False


def test_path_scope_gate_by_path_prefix(db):
    _set(db, go_readapi_enabled="true", go_readapi_percent="100",
         go_readapi_allowlist_paths="/emby/Items")
    assert gr.pick_go_readapi(db, user_id=3, endpoint="detail",
                              path="/emby/Items/abc") is True
    assert gr.pick_go_readapi(db, user_id=3, endpoint="detail",
                              path="/Items/abc") is False


def test_bucket_stable_and_monotonic(db):
    _set(db, go_readapi_enabled="true", go_readapi_percent="50")
    for uid in (1, 2, 3, 42, 1000):
        first = gr.pick_go_readapi(db, user_id=uid, endpoint="items",
                                   path="/emby/Items")
        for _ in range(3):
            assert gr.pick_go_readapi(
                db, user_id=uid, endpoint="items",
                path="/emby/Items") is first
        assert first is (gr._bucket(uid) < 50)
    hits = sum(1 for uid in range(1, 401)
               if gr.pick_go_readapi(db, user_id=uid, endpoint="items",
                                     path="/emby/Items"))
    assert 120 < hits < 280  # 50% 分桶不该严重倾斜


def test_percent_100_all_in(db):
    _set(db, go_readapi_enabled="true", go_readapi_percent="100")
    for uid in (1, 5, 99, 123456):
        assert gr.pick_go_readapi(db, user_id=uid, endpoint="views",
                                  path="/emby/Users/1/Views") is True


def test_write_config_roundtrip_and_validation(db):
    payload = gr.write_config(
        db, enabled=True, percent=25, allowlist_users=(1, 2),
        allowlist_paths=("items",), base_url="http://go-x:18082")
    db.commit()
    store.invalidate()
    assert payload["enabled"] is True
    assert payload["percent"] == 25
    assert payload["allowlist_users"] == [1, 2]
    assert payload["allowlist_paths"] == ["items"]
    assert payload["base_url"] == "http://go-x:18082"
    with pytest.raises(ValueError):
        gr.write_config(db, enabled=True, percent=101)


# ---------------------------------------------------------------------------
# 转发
# ---------------------------------------------------------------------------

def test_forward_json_passthrough_and_headers():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        return httpx.Response(
            200, content=b'{"Items":[],"TotalRecordCount":0}',
            headers={"Content-Type": "application/json",
                     "ETag": '"abc"'})

    req = _request(
        "/emby/Items", b"Ids=a&Ids=b&SearchTerm=x",
        headers={"X-Emby-Token": "tok123", "Accept": "application/json",
                 "Host": "cdn.example.com", "Cookie": "secret=1",
                 "X-Custom": "nope"})
    resp = gr.forward_readapi(req, base_url="http://go:18082",
                              endpoint="items",
                              client=_mock_client(handler))
    assert resp is not None
    assert resp.status_code == 200
    assert _collect(resp) == b'{"Items":[],"TotalRecordCount":0}'
    assert resp.headers["etag"] == '"abc"'
    # 原始 path＋query 逐字节带上（含重复参数）
    assert seen["url"] == "http://go:18082/emby/Items?Ids=a&Ids=b&SearchTerm=x"
    # 名单内头带上、名单外不带
    assert seen["headers"].get("x-emby-token") == "tok123"
    assert seen["headers"].get("host") == "cdn.example.com"
    assert "cookie" not in seen["headers"]
    assert "x-custom" not in seen["headers"]


def test_forward_image_bytes_and_conditional_headers():
    payload = bytes(range(256)) * 40

    def handler(request):
        assert request.headers.get("range") == "bytes=0-99"
        assert request.headers.get("if-none-match") == '"tag1"'
        return httpx.Response(
            206, content=payload[:100],
            headers={"Content-Type": "image/webp",
                     "Content-Range": "bytes 0-99/10240",
                     "ETag": '"tag1"',
                     "Cache-Control": "private, max-age=86400"})

    req = _request("/emby/Items/g1/Images/Primary", b"maxWidth=320",
                   headers={"Range": "bytes=0-99",
                            "If-None-Match": '"tag1"'})
    resp = gr.forward_readapi(req, base_url="http://go:18082",
                              endpoint="item_image",
                              client=_mock_client(handler))
    assert resp.status_code == 206
    assert _collect(resp) == payload[:100]
    assert resp.headers["content-range"] == "bytes 0-99/10240"
    assert resp.headers["cache-control"] == "private, max-age=86400"


def test_forward_304_passthrough():
    def handler(request):
        return httpx.Response(304, headers={"ETag": '"tag1"'})

    req = _request("/emby/Items/g1/Images/Primary", b"",
                   headers={"If-None-Match": '"tag1"'})
    resp = gr.forward_readapi(req, base_url="http://go:18082",
                              endpoint="item_image",
                              client=_mock_client(handler))
    assert resp is not None
    assert resp.status_code == 304
    assert _collect(resp) == b""


def test_forward_4xx_is_authoritative_no_fallback():
    def handler(request):
        return httpx.Response(404, content=b'{"detail":"Item not found"}',
                              headers={"Content-Type": "application/json"})

    resp = gr.forward_readapi(_request("/emby/Items/nope"),
                              base_url="http://go:18082", endpoint="detail",
                              client=_mock_client(handler))
    assert resp is not None
    assert resp.status_code == 404
    assert _collect(resp) == b'{"detail":"Item not found"}'


def test_forward_5xx_falls_back():
    before = gr.counters()["fallback_5xx"]

    def handler(request):
        return httpx.Response(500, content=b"boom")

    resp = gr.forward_readapi(_request("/emby/Items"),
                              base_url="http://go:18082", endpoint="items",
                              client=_mock_client(handler))
    assert resp is None
    assert gr.counters()["fallback_5xx"] == before + 1


def test_forward_transport_error_falls_back():
    before = gr.counters()["fallback_transport"]

    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    resp = gr.forward_readapi(_request("/emby/Items"),
                              base_url="http://go:18082", endpoint="items",
                              client=_mock_client(handler))
    assert resp is None
    assert gr.counters()["fallback_transport"] == before + 1


# ---------------------------------------------------------------------------
# maybe_forward 与 handler 接线
# ---------------------------------------------------------------------------

def test_maybe_forward_guards(db, monkeypatch):
    called = []
    monkeypatch.setattr(
        gr, "_get_client",
        lambda: _mock_client(lambda r: called.append(1) or
                             httpx.Response(200, content=b"{}")))
    req = _request("/emby/Items")
    # 请求/用户缺失恒不转发
    assert gr.maybe_forward(None, _user(1), db, endpoint="items") is None
    assert gr.maybe_forward(req, None, db, endpoint="items") is None
    # 开关关：不打 Go
    assert gr.maybe_forward(req, _user(1), db, endpoint="items") is None
    assert called == []
    # 开关开＋白名单：转发成功
    _set(db, go_readapi_enabled="true", go_readapi_allowlist_users="1",
         go_readapi_base_url="http://go:18082")
    resp = gr.maybe_forward(req, _user(1), db, endpoint="items")
    assert resp is not None and resp.status_code == 200
    assert called == [1]
    # 非白名单用户：不打 Go
    assert gr.maybe_forward(req, _user(2), db, endpoint="items") is None
    assert called == [1]


def test_handler_wiring_intros_and_counts(db, monkeypatch):
    from backend.emby_server import api

    monkeypatch.setattr(
        gr, "_get_client",
        lambda: _mock_client(lambda r: httpx.Response(
            200, content=b'{"Items":[],"TotalRecordCount":0}',
            headers={"Content-Type": "application/json"})))
    req = _request("/emby/Items/Intros")
    # 开关关：本地组装（恒空集 dict）
    local = api.items_intros(user=_user(1), request=req, db=db)
    assert isinstance(local, dict) and local["Items"] == []
    # 开关开＋白名单：同一 handler 返回 Go 的响应
    _set(db, go_readapi_enabled="true", go_readapi_allowlist_users="1",
         go_readapi_base_url="http://go:18082")
    fwd = api.items_intros(user=_user(1), request=req, db=db)
    assert not isinstance(fwd, dict)
    assert fwd.status_code == 200
    assert _collect(fwd) == b'{"Items":[],"TotalRecordCount":0}'
    # 旧式直接调用（无 request）：恒走本地、签名兼容
    direct = api.items_counts(user=_user(1), db=db)
    assert isinstance(direct, dict)


def test_fastapi_injects_request_param(db, monkeypatch):
    """user_views/items_counts 等后加的 request: Request = None 必须
    被 FastAPI 正常注入（否则线上路由拿不到 request、灰度永不命中
    或直接 422）。用真 router 组一个最小 app 验证。"""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.database import get_db
    from backend.emby_server import api as emby_api
    from backend.emby_server.auth import get_emby_user

    monkeypatch.setattr(
        gr, "_get_client",
        lambda: _mock_client(lambda r: httpx.Response(
            200, content=b'{"MovieCount":1,"SeriesCount":2}',
            headers={"Content-Type": "application/json"})))
    _set(db, go_readapi_enabled="true", go_readapi_allowlist_users="1",
         go_readapi_base_url="http://go:18082")

    app = FastAPI()
    app.include_router(emby_api.emby_router)
    app.dependency_overrides[get_emby_user] = lambda: _user(1)
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get("/emby/Items/Counts",
                      headers={"X-Emby-Token": "tok"})
    assert resp.status_code == 200
    assert resp.content == b'{"MovieCount":1,"SeriesCount":2}'


def test_items_forward_branch_does_not_double_count_search_term():
    """热搜计数恰好一笔：Go readapi 已在自身 Items 路径落账
    （迁移 MB-14），get_items 的转发分支不许再调
    _count_search_term（双计回归守卫）；本地路径保留一笔。"""
    import inspect

    from backend.emby_server import api as emby_api

    src = inspect.getsource(emby_api.get_items)
    fwd_at = src.index('if _fwd is not None:')
    local_at = src.index("result = _query_items")
    forward_block = src[fwd_at:local_at]
    assert "_count_search_term" not in forward_block
    assert "_count_search_term" in src[local_at:]
