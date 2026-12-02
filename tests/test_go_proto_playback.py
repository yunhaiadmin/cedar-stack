# -*- coding: utf-8 -*-
"""Go 协议面灰度开关接线（迁移第 5 步灰度接线 G5：playback 播放片）。

钉死口径（protocol-spec §5 S5 行＋§10 第 3 条接线点、设计稿
§1.2 播放行）：

- 拦截点只在 ``playback_info`` 顶部（鉴权依赖之后），端点只有
  PlaybackInfo 一组（POST/GET Items/{id}/PlaybackInfo 与
  Users/{uid}/Items/{id}/PlaybackInfo，/emby＋裸路径）。
- 判定两路：请求带 PlaySessionId（query 或 JSON body）→ 会话
  黏性优先，判定即会话片判定本身（pick_go_proto_session：
  bucket_for_session＋会话片比例），与该会话的上报面恒同侧，
  playback 比例与用户白名单都不能把已黏住的会话撕到另一侧；
  无会话键 → 按 user_id 分桶（playback 片比例、白名单优先，
  与 reads/writes 同口径）。
- 回落读片二态：传输失败（含已派发后失败）与 Go 5xx 一律回落
  Python 本地组装，4xx 权威透传——PlaybackInfo 无写库副作用
  （预建会话除外），不走 writes 的三态（dispatched_unknown
  恒不打点）。
"""
import asyncio
import hashlib
import json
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


def _request(path="/emby/Items/abc/PlaybackInfo", query=b"",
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


def _patch_go(monkeypatch, handler):
    monkeypatch.setattr(gp, "_get_client",
                        lambda: _mock_client(handler))


# ---------------------------------------------------------------------------
# 分桶向量与用户维度判定（无会话键路径）
# ---------------------------------------------------------------------------

def test_playback_bucket_vectors():
    def expect(uid):
        raw = f"go_proto:playback:{uid}".encode("utf-8")
        return int(hashlib.md5(raw).hexdigest()[:8], 16) % 100

    # 字面量钉死（独立算出）：命名空间与 reads/session 互不串扰
    assert gp.bucket_for_user("playback", 1) == 51
    assert gp.bucket_for_user("playback", 2) == 39
    assert gp.bucket_for_user("playback", 3) == 57
    assert gp.bucket_for_user("playback", 7) == 17
    assert gp.bucket_for_user("playback", 42) == 34
    assert gp.bucket_for_user("reads", 1) == 16
    for uid in (1, 2, 3, 7, 42, 100, 239):
        assert gp.bucket_for_user("playback", uid) == expect(uid)


def test_playback_default_off_without_rows(db):
    assert gp.pick_go_proto_playback(db, user_id=1) is False
    assert gp.pick_go_proto_playback(
        db, user_id=1, session_key="sess-alpha") is False
    ok, base = gp.go_proto_playback_route(db, user_id=1)
    assert ok is False
    assert base == gp.GO_PROTO_BASE_URL_DEFAULT


def test_playback_user_bucket_boundary_is_exact(db):
    # uid 7 的 playback 桶值 17：比例 17 不进、18 进
    _set(db, go_proto_enabled="true", go_proto_percent_playback="17")
    assert gp.pick_go_proto_playback(db, user_id=7) is False
    _set(db, go_proto_enabled="true", go_proto_percent_playback="18")
    assert gp.pick_go_proto_playback(db, user_id=7) is True


def test_playback_slice_percent_overrides_global(db):
    _set(db, go_proto_enabled="true", go_proto_percent="100",
         go_proto_percent_playback="0")
    assert gp.pick_go_proto_playback(db, user_id=1) is False
    _set(db, go_proto_enabled="true", go_proto_percent="0",
         go_proto_percent_playback="100")
    assert gp.pick_go_proto_playback(db, user_id=1) is True


def test_playback_slice_percent_invalid_falls_back_to_global(db):
    _set(db, go_proto_enabled="true", go_proto_percent="100")
    db.add(base_models.SystemConfig(
        key="go_proto_percent_playback", value="abc"))
    db.commit()
    store.invalidate()
    assert gp.go_proto_percent(db, "playback") == 100
    assert gp.pick_go_proto_playback(db, user_id=1) is True


def test_playback_anonymous_never_picked(db):
    _set(db, go_proto_enabled="true", go_proto_percent_playback="100")
    assert gp.pick_go_proto_playback(db, user_id=None) is False
    assert gp.pick_go_proto_playback(db) is False


def test_playback_allowlist_participates_on_user_path(db):
    _set(db, go_proto_enabled="true", go_proto_percent_playback="0",
         go_proto_allowlist="1")
    assert gp.pick_go_proto_playback(db, user_id=1) is True
    assert gp.pick_go_proto_playback(db, user_id=2) is False


def test_playback_rollback_switch_off(db):
    _set(db, go_proto_enabled="false", go_proto_percent_playback="100",
         go_proto_percent_session="100")
    assert gp.pick_go_proto_playback(db, user_id=1) is False
    assert gp.pick_go_proto_playback(
        db, user_id=1, session_key="sess-alpha") is False


def test_write_config_roundtrip_playback_slice(db):
    payload = gp.write_config(
        db, enabled=True, percent=0,
        slice_percents={"playback": 45}, allowlist=(),
        base_url="http://go-x:18083")
    db.commit()
    store.invalidate()
    assert payload["percent_by_slice"]["playback"] == 45
    assert "playback" in gp.WIRED_SLICES


# ---------------------------------------------------------------------------
# 会话黏性（带 PlaySessionId 路径）：与 G4 同一判定函数互证
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("session_pct,playback_pct", [
    (0, 100), (100, 0), (50, 50), (33, 90), (34, 10), (100, 100),
])
def test_playback_keyed_decision_equals_session_decision(
        db, session_pct, playback_pct):
    """带键判定恒等于会话片判定本身（同 session_key 在 session
    片与 playback 片同侧），与 playback 比例、白名单、用户桶
    全部无关——黏性不被撕裂。"""
    _set(db, go_proto_enabled="true",
         go_proto_percent_session=str(session_pct),
         go_proto_percent_playback=str(playback_pct),
         go_proto_allowlist="2")
    for key in ("sess-alpha", "sess-beta", "sess-gamma", "abc123"):
        for uid in (1, 2, 7):
            assert gp.pick_go_proto_playback(
                db, user_id=uid, session_key=key
            ) == gp.pick_go_proto_session(db, key), (
                key, uid, session_pct, playback_pct)


def test_playback_keyed_bucket_boundary_uses_session_formula(db):
    # sess-gamma 的 session 桶值 33：会话片 33 不进、34 进；
    # playback=100 也救不回/压不住带键请求
    _set(db, go_proto_enabled="true", go_proto_percent_session="33",
         go_proto_percent_playback="100")
    assert gp.pick_go_proto_playback(
        db, user_id=1, session_key="sess-gamma") is False
    _set(db, go_proto_enabled="true", go_proto_percent_session="34",
         go_proto_percent_playback="0")
    assert gp.pick_go_proto_playback(
        db, user_id=1, session_key="sess-gamma") is True
    # 决定键的就是 bucket_for_session 同一公式
    assert gp.bucket_for_session("sess-gamma") == 33


def test_playback_allowlist_cannot_rescue_keyed_request(db):
    """白名单只管用户维度：会话片 0 时，带键请求即使用户在
    白名单内、playback=100，也恒留 Python（与上报面同侧）。"""
    _set(db, go_proto_enabled="true", go_proto_percent_session="0",
         go_proto_percent_playback="100", go_proto_allowlist="1")
    assert gp.pick_go_proto_playback(db, user_id=1) is True
    assert gp.pick_go_proto_playback(
        db, user_id=1, session_key="sess-alpha") is False


def test_playback_blank_key_falls_back_to_user_path(db):
    _set(db, go_proto_enabled="true", go_proto_percent_session="0",
         go_proto_percent_playback="100")
    assert gp.pick_go_proto_playback(
        db, user_id=1, session_key="") is True
    assert gp.pick_go_proto_playback(
        db, user_id=1, session_key="   ") is True
    assert gp.pick_go_proto_playback(
        db, user_id=1, session_key=None) is True


# ---------------------------------------------------------------------------
# 会话键提取（query 优先、其次已缓存 JSON body）
# ---------------------------------------------------------------------------

def test_session_key_extraction_sources():
    req = _request(query=b"PlaySessionId=sess-query&UserId=1")
    assert gp._playback_session_key(req) == "sess-query"
    body = json.dumps({"PlaySessionId": "sess-body"}).encode()
    req = _request(body=body)
    assert gp._playback_session_key(req) == "sess-body"
    # query 优先于 body
    req = _request(query=b"PlaySessionId=sess-query", body=body)
    assert gp._playback_session_key(req) == "sess-query"
    # 空 query 值不遮挡 body
    req = _request(query=b"PlaySessionId=", body=body)
    assert gp._playback_session_key(req) == "sess-body"


def test_session_key_extraction_misses():
    assert gp._playback_session_key(_request()) is None
    assert gp._playback_session_key(
        _request(query=b"PlaySessionId=%20")) is None
    assert gp._playback_session_key(_request(body=b"not-json")) is None
    assert gp._playback_session_key(
        _request(body=b'{"PlaySessionId": 42}')) is None
    assert gp._playback_session_key(
        _request(body=b'{"PlaySessionId": "  "}')) is None
    assert gp._playback_session_key(
        _request(body=b'{"DeviceProfile": {}}')) is None


# ---------------------------------------------------------------------------
# maybe_forward_playback：守卫＋二态回落逐项
# ---------------------------------------------------------------------------

def test_maybe_playback_guards(db, monkeypatch):
    called = []
    _patch_go(monkeypatch, lambda r: called.append(1) or
              httpx.Response(200, content=b"{}"))
    req = _request(body=b"{}")
    assert gp.maybe_forward_playback(None, _user(1), db) is None
    assert gp.maybe_forward_playback(req, None, db) is None
    assert gp.maybe_forward_playback(
        req, types.SimpleNamespace(), db) is None
    # 开关关：不打 Go
    assert gp.maybe_forward_playback(req, _user(1), db) is None
    assert called == []
    # 全开：转发
    _set(db, go_proto_enabled="true", go_proto_percent_playback="100",
         go_proto_base_url="http://go:18083")
    resp = gp.maybe_forward_playback(req, _user(1), db)
    assert resp is not None and resp.status_code == 200
    assert called == [1]


def test_playback_forward_two_state_fallback(db, monkeypatch):
    """二态：传输失败（含已派发后的 ReadTimeout）与 Go 5xx 一律
    回落（返回 None）；dispatched_unknown 恒不打点（非三态）。"""
    _set(db, go_proto_enabled="true", go_proto_percent_playback="100",
         go_proto_base_url="http://go:18083")
    req = _request(body=b'{"DeviceProfile":{}}')

    def go_forward(handler):
        _patch_go(monkeypatch, handler)
        return gp.maybe_forward_playback(req, _user(1), db)

    before_t = gp.counters()["fallback_transport"]
    before_5 = gp.counters()["fallback_5xx"]
    before_u = gp.counters()["dispatched_unknown"]

    def _connect(request):
        raise httpx.ConnectError("refused", request=request)
    assert go_forward(_connect) is None

    def _read_timeout(request):
        raise httpx.ReadTimeout("slow", request=request)
    # 已派发结果未知也回落：PlaybackInfo 无写库副作用（预建除外）
    assert go_forward(_read_timeout) is None

    assert go_forward(lambda r: httpx.Response(500, content=b"x")) is None
    assert gp.counters()["fallback_transport"] == before_t + 2
    assert gp.counters()["fallback_5xx"] == before_5 + 1
    assert gp.counters()["dispatched_unknown"] == before_u

    # 4xx 权威透传、2xx 原样透传
    resp = go_forward(lambda r: httpx.Response(
        403, content=b'{"detail":"gate"}',
        headers={"Content-Type": "application/json"}))
    assert resp is not None and resp.status_code == 403
    assert _collect(resp) == b'{"detail":"gate"}'
    resp = go_forward(lambda r: httpx.Response(
        200, content=b'{"MediaSources":[]}',
        headers={"Content-Type": "application/json"}))
    assert resp is not None and resp.status_code == 200
    assert _collect(resp) == b'{"MediaSources":[]}'


def test_playback_forward_byte_fidelity(db, monkeypatch):
    """转发逐字节：原始 body 与 query 原样到达 Go。"""
    seen = {}

    def handler(request):
        seen["body"] = request.content
        seen["url"] = str(request.url)
        return httpx.Response(200, content=b"{}",
                              headers={"Content-Type":
                                       "application/json"})

    _patch_go(monkeypatch, handler)
    _set(db, go_proto_enabled="true", go_proto_percent_playback="100",
         go_proto_base_url="http://go:18083")
    raw = b'{"DeviceProfile":{"Name":"tv"},"MaxStreamingBitrate":8000000}'
    req = _request(query=b"UserId=9&IsPlayback=true",
                   headers={"X-Emby-Token": "tok",
                            "Content-Type": "application/json"},
                   body=raw)
    resp = gp.maybe_forward_playback(req, _user(1), db)
    assert resp is not None and resp.status_code == 200
    assert seen["body"] == raw
    assert seen["url"] == (
        "http://go:18083/emby/Items/abc/PlaybackInfo"
        "?UserId=9&IsPlayback=true")


def test_playback_keyed_forward_uses_session_side(db, monkeypatch):
    """maybe 层黏性：session=100/playback=0 时带键走 Go、无键
    留本地；session=0/playback=100 时带键留本地、无键走 Go。"""
    called = []
    _patch_go(monkeypatch, lambda r: called.append(1) or
              httpx.Response(200, content=b"{}"))
    keyed = _request(query=b"PlaySessionId=sess-alpha", body=b"{}")
    plain = _request(body=b"{}")
    _set(db, go_proto_enabled="true", go_proto_percent_session="100",
         go_proto_percent_playback="0",
         go_proto_base_url="http://go:18083")
    assert gp.maybe_forward_playback(keyed, _user(1), db) is not None
    assert gp.maybe_forward_playback(plain, _user(1), db) is None
    _set(db, go_proto_enabled="true", go_proto_percent_session="0",
         go_proto_percent_playback="100",
         go_proto_base_url="http://go:18083")
    assert gp.maybe_forward_playback(keyed, _user(1), db) is None
    assert gp.maybe_forward_playback(plain, _user(1), db) is not None
    assert len(called) == 2


# ---------------------------------------------------------------------------
# 真 router 端点矩阵（emby_router 生产形态，playback_info 本体）
# ---------------------------------------------------------------------------

@pytest.fixture()
def wired(db, db_factory, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import backend.database as database
    from backend.database import get_db
    from backend.emby_server import api as emby_api
    from backend.emby_server.auth import get_emby_user

    monkeypatch.setattr(database, "SessionLocal", db_factory)
    user = base_models.WebUser(
        username="g5user", password_hash="x", is_active=True,
        is_staff=True)
    db.add(user)
    lib = em.Library(guid="g5libguid", name="g5库",
                     collection_type="movies", is_enabled=True)
    db.add(lib)
    db.flush()
    item = em.MediaItem(
        guid="g5itemguid00000000000000000000", library_id=lib.id,
        item_type="movie", name="G5 Movie", file_path="/tmp/g5.mp4",
        container="mp4", sort_name="G5 Movie",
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
    app.include_router(emby_api.emby_router)
    app.dependency_overrides[get_emby_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app, raise_server_exceptions=False)
    return types.SimpleNamespace(
        client=client, hits=hits, user=user, item=item, db=db)


def _pi(client, guid, method="post", suffix="", query=""):
    url = f"/emby/Items/{guid}/PlaybackInfo{query}"
    hdr = {"X-Emby-Token": "t"}
    if method == "post":
        return client.post(url, headers=hdr, json={})
    return client.get(url, headers=hdr)


def test_router_default_off_zero_behavior_change(wired):
    c = wired.client
    r = _pi(c, wired.item.guid)
    # 本地组装：无订阅用户被付费墙/门禁 403，绝不是 Go 的回话
    assert r.status_code == 403
    assert r.content != b"GO-PROTO"
    r = _pi(c, wired.item.guid, method="get")
    assert r.status_code == 403 and r.content != b"GO-PROTO"
    assert wired.hits == []


def test_router_playback_100_all_registrations_go(wired):
    _set(wired.db, go_proto_enabled="true",
         go_proto_percent_playback="100",
         go_proto_base_url="http://go:18083")
    c = wired.client
    g = wired.item.guid
    for method in ("post", "get"):
        r = _pi(c, g, method=method)
        assert r.status_code == 200 and r.content == b"GO-PROTO", method
    # 裸路径与 Users 前缀形态同侧
    r = c.post(f"/Items/{g}/PlaybackInfo",
               headers={"X-Emby-Token": "t"}, json={})
    assert r.status_code == 200 and r.content == b"GO-PROTO"
    r = c.post(f"/emby/Users/{wired.user.id}/Items/{g}/PlaybackInfo",
               headers={"X-Emby-Token": "t"}, json={})
    assert r.status_code == 200 and r.content == b"GO-PROTO"
    assert wired.hits == [
        ("POST", f"/emby/Items/{g}/PlaybackInfo"),
        ("GET", f"/emby/Items/{g}/PlaybackInfo"),
        ("POST", f"/Items/{g}/PlaybackInfo"),
        ("POST", f"/emby/Users/{wired.user.id}/Items/{g}/PlaybackInfo"),
    ]


def test_router_other_slices_do_not_leak_into_playback(wired):
    """只开 static/reads/writes/session：播放面仍走本地。"""
    _set(wired.db, go_proto_enabled="true",
         go_proto_percent_static="100", go_proto_percent_reads="100",
         go_proto_percent_writes="100", go_proto_percent_session="100",
         go_proto_base_url="http://go:18083")
    c = wired.client
    r = _pi(c, wired.item.guid)
    assert r.status_code == 403 and r.content != b"GO-PROTO"
    assert wired.hits == []


def test_router_session_stickiness_both_directions(wired):
    """带 PlaySessionId 的 PlaybackInfo 与上报面同侧：
    session=100/playback=0 → 带键走 Go、无键留本地；
    session=0/playback=100 → 带键留本地、无键走 Go。"""
    c = wired.client
    g = wired.item.guid
    _set(wired.db, go_proto_enabled="true",
         go_proto_percent_session="100", go_proto_percent_playback="0",
         go_proto_base_url="http://go:18083")
    r = _pi(c, g, query="?PlaySessionId=sess-alpha")
    assert r.status_code == 200 and r.content == b"GO-PROTO"
    r = _pi(c, g)
    assert r.status_code == 403 and r.content != b"GO-PROTO"
    _set(wired.db, go_proto_enabled="true",
         go_proto_percent_session="0", go_proto_percent_playback="100",
         go_proto_base_url="http://go:18083")
    r = _pi(c, g, query="?PlaySessionId=sess-alpha")
    assert r.status_code == 403 and r.content != b"GO-PROTO"
    r = _pi(c, g)
    assert r.status_code == 200 and r.content == b"GO-PROTO"
    assert [h[1] for h in wired.hits] == [
        f"/emby/Items/{g}/PlaybackInfo",
        f"/emby/Items/{g}/PlaybackInfo",
    ]


# ---------------------------------------------------------------------------
# 回归（#610 返修）：handler 顶部预读 fail-safe
# ---------------------------------------------------------------------------

def test_handler_unreadable_body_falls_back_to_local(db, monkeypatch):
    """Request 无 receive 通道（既有测试直调 handler 的形态）时，
    顶部 ``await request.body()`` 必抛 RuntimeError（Receive
    channel has not been made available）。预读必须 fail-safe：
    跳过灰度转发、本地正常组装，绝不让异常冒出 handler。本体
    读体（request.json()）本就 try/except 容错，此形态下原行为
    是 body={} 照常组装。本例灰度开到 playback=100 并挂 mock
    Go：体不可读 → 框架按「体不可读→不转发」留本地
    （_forward_body），Go 零命中、响应为本地组装体。"""
    import uuid
    from datetime import datetime

    from backend.emby_server import api, delivery_plan, playback_gate
    from backend.emby_server import probe_worker, stream_accel
    from backend.emby_server import transfer_variant as _tv

    user = base_models.WebUser(username="g5fix", password_hash="x",
                               is_active=True)
    db.add(user)
    lib = em.Library(guid=uuid.uuid4().hex, name="影库",
                     collection_type="movies", is_enabled=True)
    db.add(lib)
    db.flush()
    item = em.MediaItem(
        guid=uuid.uuid4().hex, library_id=lib.id, item_type="movie",
        name="回归片", sort_name="回归片",
        file_path="mount://1/MoviePilot/电影/回归片/R.mkv",
        is_hidden=False, date_added=datetime.now(),
        height=1080, width=1920, size=1_000_000_000,
        bitrate=8_000_000, duration_ticks=36_000_000_000,
        container="mkv")
    db.add(item)
    db.commit()
    db.refresh(user)
    db.refresh(item)
    guid = item.guid

    monkeypatch.setattr(api, "ensure_playback_allowed",
                        lambda db_, u_: None)
    monkeypatch.setattr(api, "_library_scope", lambda db_, u_: None)
    monkeypatch.setattr(playback_gate, "binding_required_for_item",
                        lambda db_, it: False)
    monkeypatch.setattr(probe_worker, "maybe_enqueue",
                        lambda db_, it: None)
    monkeypatch.setattr(delivery_plan, "spawn_ensure_plan",
                        lambda *a, **k: None)
    monkeypatch.setattr(stream_accel, "rewrite_playback_urls_unified",
                        lambda db_, s, base: (s, None))
    monkeypatch.setattr(_tv, "resolve_play_file_id",
                        lambda db_, it, u: ("", None))

    hits = []

    def handler(request):
        hits.append(str(request.url))
        return httpx.Response(200, content=b"GO-PROTO")

    _patch_go(monkeypatch, handler)
    _set(db, go_proto_enabled="true", go_proto_percent_playback="100",
         go_proto_base_url="http://go:18083")

    # POST + content-length 非空、无 receive 通道：body() 必抛错。
    req = _request(path=f"/emby/Items/{guid}/PlaybackInfo",
                   headers={"Content-Length": "42"}, method="POST")
    resp = asyncio.run(api.playback_info(
        guid, req, user_id="", user=user, db=db))
    assert hits == []
    assert resp["MediaSources"][0]["Id"] == guid
