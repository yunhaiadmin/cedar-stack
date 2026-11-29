# -*- coding: utf-8 -*-
"""Go 中继灰度开关接线（迁移第 1 步后半段）。

钉死口径：
- 无行＝全关（默认关是迁移的一键回滚点，不许漂移成默认开）；
- 白名单（用户/条目）优先于比例；比例按 (user_id, item_id)
  稳定分桶，同用户同条目恒落同一侧；
- 回滚＝只改 go_relay_enabled 一个键即全量回 Python；
- 代理出流：凭据头转 X-Relay-Fwd-*（值 URL 转义）、X-Pickcode
  同名头、Range 原样；响应头到达前的传输失败回 None（调用方
  回落 Python 中继），到达后状态码/头/字节原样透传。
"""
import asyncio
import os

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from starlette.requests import Request

from backend import models as base_models
from backend.emby_server import go_relay as gr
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
    config_service.save_config(db, values, schema="go_relay",
                               descriptions=gr.DESCRIPTIONS)
    db.commit()
    store.invalidate()


# ---------------------------------------------------------------------------
# 开关判定
# ---------------------------------------------------------------------------

def test_default_off_without_rows(db):
    assert gr.go_relay_enabled(db) is False
    assert gr.pick_go_relay(db, user_id=1, item_id=2) is False
    ok, base = gr.go_relay_route(db, user_id=1, item_id=2)
    assert ok is False
    assert base == gr.GO_RELAY_BASE_URL_DEFAULT


def test_enabled_but_percent_zero_and_no_allowlist_stays_off(db):
    _set(db, go_relay_enabled="true", go_relay_percent="0")
    assert gr.pick_go_relay(db, user_id=1, item_id=2) is False


def test_allowlist_user_and_item_hit(db):
    _set(db, go_relay_enabled="true", go_relay_percent="0",
         go_relay_allowlist_users="7, 9",
         go_relay_allowlist_items="42")
    assert gr.pick_go_relay(db, user_id=7, item_id=1) is True
    assert gr.pick_go_relay(db, user_id=9, item_id=1) is True
    assert gr.pick_go_relay(db, user_id=1, item_id=42) is True
    assert gr.pick_go_relay(db, user_id=1, item_id=43) is False


def test_allowlist_ignored_when_master_off(db):
    _set(db, go_relay_enabled="false", go_relay_percent="100",
         go_relay_allowlist_users="7")
    assert gr.pick_go_relay(db, user_id=7, item_id=1) is False


def test_percent_100_all_go(db):
    _set(db, go_relay_enabled="true", go_relay_percent="100")
    for uid in (1, 2, 3):
        for iid in (10, 20, 30):
            assert gr.pick_go_relay(db, user_id=uid, item_id=iid) is True


def test_percent_bucketing_is_stable_and_roughly_even(db):
    _set(db, go_relay_enabled="true", go_relay_percent="50")
    hits = 0
    total = 0
    for uid in range(1, 41):
        for iid in range(100, 140):
            first = gr.pick_go_relay(db, user_id=uid, item_id=iid)
            second = gr.pick_go_relay(db, user_id=uid, item_id=iid)
            assert first == second  # 同用户同条目恒定
            hits += 1 if first else 0
            total += 1
    ratio = hits / total
    assert 0.35 < ratio < 0.65


def test_one_key_rollback(db):
    _set(db, go_relay_enabled="true", go_relay_percent="100",
         go_relay_allowlist_users="7")
    assert gr.pick_go_relay(db, user_id=7, item_id=1) is True
    _set(db, go_relay_enabled="false")
    assert gr.pick_go_relay(db, user_id=7, item_id=1) is False
    assert gr.pick_go_relay(db, user_id=1, item_id=1) is False


def test_invalid_percent_falls_back_to_zero(db):
    _set(db, go_relay_enabled="true")
    # save_config 的家族校验会拒非法 int，这里直改行模拟脏数据
    from backend import models as bm
    row = db.query(bm.SystemConfig).filter_by(
        key=gr.KEY_GO_RELAY_PERCENT).first()
    if row is None:
        db.add(bm.SystemConfig(key=gr.KEY_GO_RELAY_PERCENT,
                               value="abc"))
    else:
        row.value = "abc"
    db.commit()
    store.invalidate()
    assert gr.go_relay_percent(db) == 0
    assert gr.pick_go_relay(db, user_id=1, item_id=1) is False


def test_base_url_override(db):
    _set(db, go_relay_base_url="http://127.0.0.1:18099")
    assert gr.go_relay_base_url(db) == "http://127.0.0.1:18099"


def test_write_config_roundtrip(db):
    payload = gr.write_config(
        db, enabled=True, percent=25, allowlist_users=[3, 1],
        allowlist_items=[9], base_url="http://x:1")
    db.commit()
    store.invalidate()
    assert payload["enabled"] is True
    assert payload["percent"] == 25
    assert payload["allowlist_users"] == [1, 3]
    assert payload["allowlist_items"] == [9]
    assert payload["base_url"] == "http://x:1"


# ---------------------------------------------------------------------------
# 出流代理
# ---------------------------------------------------------------------------

def _request(range_header=None):
    headers = []
    if range_header:
        headers.append((b"range", range_header.encode()))
    scope = {"type": "http", "method": "GET", "path": "/Videos/1/stream",
             "headers": headers}
    return Request(scope)


async def _drain(resp):
    body = b""
    async for chunk in resp.body_iterator:
        body += chunk
    return body


async def _serve_and_drain(*args, **kwargs):
    resp = await gr.serve_go_mount_relay(*args, **kwargs)
    if resp is None:
        return None, None
    return resp, await _drain(resp)


def test_proxy_success_maps_headers_and_forwards(monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["headers"] = request.headers
        return httpx.Response(
            206, content=b"hello-bytes",
            headers={"Content-Range": "bytes 0-10/100",
                     "Content-Type": "video/x-matroska",
                     "ETag": '"abc"'})

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler))
    monkeypatch.setattr(gr, "_go_relay_client", lambda: client)
    resp, body = asyncio.run(_serve_and_drain(
        _request("bytes=0-10"),
        "http://rcd:5574/[paul_emby:]/a b.mkv",
        {"Cookie": "a=1&b=2", "User-Agent": "UA/1.0",
         "X-Pickcode": "pc123"},
        media_type="video/mp4", hot_identity="mount:fid9",
        base_url="http://go-relay:18081"))
    assert resp is not None
    assert resp.status_code == 206
    assert resp.headers["content-range"] == "bytes 0-10/100"
    assert resp.headers["etag"] == '"abc"'
    assert body == b"hello-bytes"
    sent = seen["headers"]
    assert sent["range"] == "bytes=0-10"
    assert sent["x-pickcode"] == "pc123"
    import urllib.parse as up
    assert up.unquote(sent["x-relay-fwd-cookie"]) == "a=1&b=2"
    assert up.unquote(sent["x-relay-fwd-user-agent"]) == "UA/1.0"
    url = seen["url"]
    assert "identity=mount%3Afid9" in url
    assert "media_type=video%2Fmp4" in url
    assert "u=http%3A%2F%2Frcd%3A5574" in url


def test_proxy_connect_error_falls_back(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler))
    monkeypatch.setattr(gr, "_go_relay_client", lambda: client)
    resp = asyncio.run(gr.serve_go_mount_relay(
        _request(), "http://rcd:5574/x.mkv", {},
        base_url="http://go-relay:18081"))
    assert resp is None


def test_proxy_upstream_error_status_passes_through(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, content=b'{"detail": "x"}',
                              headers={"Content-Type": "application/json"})

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler))
    monkeypatch.setattr(gr, "_go_relay_client", lambda: client)
    resp = asyncio.run(gr.serve_go_mount_relay(
        _request(), "http://rcd:5574/x.mkv", {},
        base_url="http://go-relay:18081"))
    assert resp is not None
    assert resp.status_code == 404
