# -*- coding: utf-8 -*-
"""Go 协议面灰度开关接线（迁移第 5 步灰度接线 G6：stream 流片）。

钉死口径（设计稿 §6 G6 行＋U4 盘点定版）：

- 拦截点四处收口：``video_stream`` 函数体顶部（stream.
  {container}/后缀组/裸流/HLS 通配全部委派到它）、
  ``mount_routes.mounted_item_file``（/Items/{id}/File）、
  ``media_routes.download_item``（/Items/{id}/Download）、
  ``stream_routes._serve_subtitle``（字幕两注册收口点）。
- 判定沿 G5 playback 先例：带 PlaySessionId → 会话片黏性
  判定本身（与上报面/PlaybackInfo 恒同侧，stream 比例与
  白名单都撕不开）；无键 → stream 片自身判定（白名单优先、
  按 user_id 分桶 md5("go_proto:stream:{user_id}")，匿名
  恒不进）。
- 转发分两路：主流/File/Download 走 stream 专用变体——请求
  头补 Range、stream 专用 httpx 客户端（read 超时关闭、独立
  连接池，与共享客户端不是同一对象、参数不同）、响应头透
  传加 Content-Disposition；字幕走普通 forward_proto（共用
  享客户端）。回落两路同读片二态：出字节前传输失败/5xx 回
  Python、4xx 权威透传、dispatched_unknown 恒不打点。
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


def _request(path="/emby/Videos/abc/stream.mkv", query=b"",
             headers=None, method="GET", body=None):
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


def _patch_stream_go(monkeypatch, handler):
    monkeypatch.setattr(gp, "_get_stream_client",
                        lambda: _mock_client(handler))


def _patch_go(monkeypatch, handler):
    monkeypatch.setattr(gp, "_get_client",
                        lambda: _mock_client(handler))


# ---------------------------------------------------------------------------
# 分桶向量与片键（用户维度判定，无会话键路径）
# ---------------------------------------------------------------------------

def test_stream_bucket_vectors():
    def expect(uid):
        raw = f"go_proto:stream:{uid}".encode("utf-8")
        return int(hashlib.md5(raw).hexdigest()[:8], 16) % 100

    # 字面量钉死（独立算出）：命名空间与 reads/playback 互不串扰
    assert gp.bucket_for_user("stream", 1) == 70
    assert gp.bucket_for_user("stream", 2) == 33
    assert gp.bucket_for_user("stream", 3) == 35
    assert gp.bucket_for_user("stream", 7) == 21
    assert gp.bucket_for_user("stream", 42) == 80
    assert gp.bucket_for_user("reads", 1) == 16
    assert gp.bucket_for_user("playback", 1) == 51
    for uid in (1, 2, 3, 7, 42, 100, 239):
        assert gp.bucket_for_user("stream", uid) == expect(uid)


def test_stream_key_registered():
    assert gp.KEY_GO_PROTO_PERCENT_STREAM == "go_proto_percent_stream"
    assert gp.DESCRIPTIONS[gp.KEY_GO_PROTO_PERCENT_STREAM]
    assert "stream" in gp.SLICES
    assert "stream" in gp.WIRED_SLICES


def test_stream_default_off_without_rows(db):
    assert gp.pick_go_proto_stream(db, user_id=1) is False
    assert gp.pick_go_proto_stream(
        db, user_id=1, session_key="sess-alpha") is False
    ok, base = gp.go_proto_stream_route(db, user_id=1)
    assert ok is False
    assert base == gp.GO_PROTO_BASE_URL_DEFAULT


def test_stream_unset_slice_key_never_picked(db):
    # 只开总开关：全局与片键都未配 → 有效比例 0 → 不转发
    _set(db, go_proto_enabled="true")
    assert gp.pick_go_proto_stream(db, user_id=1) is False
    # 全局 100 但片键显式 0：片键优先，不转发
    _set(db, go_proto_enabled="true", go_proto_percent="100",
         go_proto_percent_stream="0")
    assert gp.pick_go_proto_stream(db, user_id=1) is False


def test_stream_user_bucket_boundary_is_exact(db):
    # uid 7 的 stream 桶值 21：比例 21 不进、22 进
    _set(db, go_proto_enabled="true", go_proto_percent_stream="21")
    assert gp.pick_go_proto_stream(db, user_id=7) is False
    _set(db, go_proto_enabled="true", go_proto_percent_stream="22")
    assert gp.pick_go_proto_stream(db, user_id=7) is True


def test_stream_slice_percent_overrides_global(db):
    _set(db, go_proto_enabled="true", go_proto_percent="0",
         go_proto_percent_stream="100")
    assert gp.pick_go_proto_stream(db, user_id=1) is True


def test_stream_anonymous_never_picked(db):
    _set(db, go_proto_enabled="true", go_proto_percent_stream="100")
    assert gp.pick_go_proto_stream(db, user_id=None) is False
    assert gp.pick_go_proto_stream(db) is False


def test_stream_allowlist_participates_on_user_path(db):
    _set(db, go_proto_enabled="true", go_proto_percent_stream="0",
         go_proto_allowlist="1")
    assert gp.pick_go_proto_stream(db, user_id=1) is True
    assert gp.pick_go_proto_stream(db, user_id=2) is False


def test_stream_rollback_switch_off(db):
    _set(db, go_proto_enabled="false", go_proto_percent_stream="100",
         go_proto_percent_session="100")
    assert gp.pick_go_proto_stream(db, user_id=1) is False
    assert gp.pick_go_proto_stream(
        db, user_id=1, session_key="sess-alpha") is False


def test_write_config_roundtrip_stream_slice(db):
    payload = gp.write_config(
        db, enabled=True, percent=0,
        slice_percents={"stream": 30}, allowlist=(),
        base_url="http://go-x:18083")
    db.commit()
    store.invalidate()
    assert payload["percent_by_slice"]["stream"] == 30


# ---------------------------------------------------------------------------
# 会话黏性（带 PlaySessionId 路径）：与 G4/G5 同一判定函数互证
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("session_pct,stream_pct", [
    (0, 100), (100, 0), (50, 50), (33, 90), (34, 10), (100, 100),
])
def test_stream_keyed_decision_equals_session_decision(
        db, session_pct, stream_pct):
    """带键判定恒等于会话片判定本身（同 session_key 在 session
    片与 stream 片同侧），与 stream 比例、白名单、用户桶全部
    无关——黏性不被撕裂。"""
    _set(db, go_proto_enabled="true",
         go_proto_percent_session=str(session_pct),
         go_proto_percent_stream=str(stream_pct),
         go_proto_allowlist="2")
    for key in ("sess-alpha", "sess-beta", "sess-gamma", "abc123"):
        for uid in (1, 2, 7):
            assert gp.pick_go_proto_stream(
                db, user_id=uid, session_key=key
            ) == gp.pick_go_proto_session(db, key), (
                key, uid, session_pct, stream_pct)


def test_stream_keyed_bucket_boundary_uses_session_formula(db):
    # sess-gamma 的 session 桶值 33：会话片 33 不进、34 进；
    # stream=100 也救不回/压不住带键请求
    _set(db, go_proto_enabled="true", go_proto_percent_session="33",
         go_proto_percent_stream="100")
    assert gp.pick_go_proto_stream(
        db, user_id=1, session_key="sess-gamma") is False
    _set(db, go_proto_enabled="true", go_proto_percent_session="34",
         go_proto_percent_stream="0")
    assert gp.pick_go_proto_stream(
        db, user_id=1, session_key="sess-gamma") is True
    assert gp.bucket_for_session("sess-gamma") == 33


def test_stream_allowlist_cannot_rescue_keyed_request(db):
    """白名单只管用户维度：会话片 0 时，带键请求即使用户在
    白名单内、stream=100，也恒留 Python（与上报面同侧）。"""
    _set(db, go_proto_enabled="true", go_proto_percent_session="0",
         go_proto_percent_stream="100", go_proto_allowlist="1")
    assert gp.pick_go_proto_stream(db, user_id=1) is True
    assert gp.pick_go_proto_stream(
        db, user_id=1, session_key="sess-alpha") is False


def test_stream_blank_key_falls_back_to_user_path(db):
    _set(db, go_proto_enabled="true", go_proto_percent_session="0",
         go_proto_percent_stream="100")
    assert gp.pick_go_proto_stream(
        db, user_id=1, session_key="") is True
    assert gp.pick_go_proto_stream(
        db, user_id=1, session_key="   ") is True
    assert gp.pick_go_proto_stream(
        db, user_id=1, session_key=None) is True


# ---------------------------------------------------------------------------
# stream 专用客户端：与共享客户端独立（对象/超时/连接池参数）
# ---------------------------------------------------------------------------

def test_stream_client_is_independent(monkeypatch):
    # httpx 构造客户端时读代理 env：本机沙箱的代理变量会让构造
    # 失败，先摘掉（与本地跑测试的口径一致）。
    for var in ("http_proxy", "https_proxy", "HTTP_PROXY",
                "HTTPS_PROXY", "ALL_PROXY", "all_proxy",
                "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(gp, "_CLIENT", None)
    monkeypatch.setattr(gp, "_STREAM_CLIENT", None)
    shared = gp._get_client()
    stream = gp._get_stream_client()
    try:
        assert stream is not shared
        # 各自单例：重复取仍是同一对象
        assert gp._get_stream_client() is stream
        assert gp._get_client() is shared
        # read 超时：stream 关闭（长流合法长间隔）、共享 30s
        assert stream.timeout.read is None
        assert shared.timeout.read == 30.0
        assert stream.timeout.connect == shared.timeout.connect == 2.0
        # 连接池独立且上限单独放大
        assert stream._transport._pool._max_connections == 256
        assert shared._transport._pool._max_connections == 64
    finally:
        stream.close()
        shared.close()


# ---------------------------------------------------------------------------
# maybe_forward_stream：守卫＋Range 透传＋二态回落逐项
# ---------------------------------------------------------------------------

def test_maybe_stream_guards(db, monkeypatch):
    called = []
    _patch_stream_go(monkeypatch, lambda r: called.append(1) or
                     httpx.Response(200, content=b"GO"))
    req = _request()
    assert gp.maybe_forward_stream(None, _user(1), db) is None
    assert gp.maybe_forward_stream(req, None, db) is None
    assert gp.maybe_forward_stream(
        req, types.SimpleNamespace(), db) is None
    # 开关关：不打 Go
    assert gp.maybe_forward_stream(req, _user(1), db) is None
    assert called == []
    # 全开：转发
    _set(db, go_proto_enabled="true", go_proto_percent_stream="100",
         go_proto_base_url="http://go:18083")
    resp = gp.maybe_forward_stream(req, _user(1), db)
    assert resp is not None and resp.status_code == 200
    assert called == [1]


def test_stream_forward_range_and_byte_fidelity(db, monkeypatch):
    """转发保真：Range 头必须透传到 Go（丢了 seek 全坏），原始
    path＋query 逐字节到达；206＋Content-Range 原样回传。"""
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["range"] = request.headers.get("range")
        seen["token"] = request.headers.get("x-emby-token")
        return httpx.Response(
            206, content=b"PART",
            headers={"Content-Type": "video/x-matroska",
                     "Content-Range": "bytes 100-103/9999",
                     "Accept-Ranges": "bytes",
                     "Content-Length": "4"})

    _patch_stream_go(monkeypatch, handler)
    _set(db, go_proto_enabled="true", go_proto_percent_stream="100",
         go_proto_base_url="http://go:18083")
    req = _request(query=b"MediaSourceId=ms1&Static=false",
                   headers={"Range": "bytes=100-",
                            "X-Emby-Token": "tok"})
    resp = gp.maybe_forward_stream(req, _user(1), db)
    assert resp is not None and resp.status_code == 206
    assert seen["range"] == "bytes=100-"
    assert seen["token"] == "tok"
    assert seen["url"] == (
        "http://go:18083/emby/Videos/abc/stream.mkv"
        "?MediaSourceId=ms1&Static=false")
    assert resp.headers["Content-Range"] == "bytes 100-103/9999"
    assert _collect(resp) == b"PART"


def test_stream_forward_uses_stream_client_not_shared(db, monkeypatch):
    """大响应端点只走 stream 专用客户端：共享客户端被换成必炸
    实现时转发照常（证明没碰共享客户端）。"""
    def _boom():
        raise AssertionError("forward_proto_stream 碰了共享客户端")

    monkeypatch.setattr(gp, "_get_client", _boom)
    _patch_stream_go(monkeypatch,
                     lambda r: httpx.Response(200, content=b"GO"))
    _set(db, go_proto_enabled="true", go_proto_percent_stream="100",
         go_proto_base_url="http://go:18083")
    resp = gp.maybe_forward_stream(_request(), _user(1), db)
    assert resp is not None and resp.status_code == 200


def test_stream_forward_two_state_fallback(db, monkeypatch):
    """二态：出字节前传输失败（含已派发后 ReadTimeout）与
    Go 5xx 一律回落（返回 None）；4xx 权威透传；
    dispatched_unknown 恒不打点（非三态）。"""
    _set(db, go_proto_enabled="true", go_proto_percent_stream="100",
         go_proto_base_url="http://go:18083")
    req = _request()

    def go_forward(handler):
        _patch_stream_go(monkeypatch, handler)
        return gp.maybe_forward_stream(req, _user(1), db)

    before_t = gp.counters()["fallback_transport"]
    before_5 = gp.counters()["fallback_5xx"]
    before_u = gp.counters()["dispatched_unknown"]

    def _connect(request):
        raise httpx.ConnectError("refused", request=request)
    assert go_forward(_connect) is None

    def _read_timeout(request):
        raise httpx.ReadTimeout("slow", request=request)
    assert go_forward(_read_timeout) is None

    assert go_forward(lambda r: httpx.Response(500, content=b"x")) is None
    assert gp.counters()["fallback_transport"] == before_t + 2
    assert gp.counters()["fallback_5xx"] == before_5 + 1
    assert gp.counters()["dispatched_unknown"] == before_u

    # 4xx 权威透传、2xx/3xx 原样透传（含 302 直链形态）
    resp = go_forward(lambda r: httpx.Response(
        404, content=b'{"detail":"no"}',
        headers={"Content-Type": "application/json"}))
    assert resp is not None and resp.status_code == 404
    assert _collect(resp) == b'{"detail":"no"}'
    resp = go_forward(lambda r: httpx.Response(
        302, headers={"Location": "https://cdn.example/x.mkv"}))
    assert resp is not None and resp.status_code == 302


def test_maybe_stream_keyed_forward_uses_session_side(db, monkeypatch):
    """maybe 层黏性：session=100/stream=0 时带键走 Go、无键留
    本地；session=0/stream=100 时带键留本地、无键走 Go。"""
    called = []
    _patch_stream_go(monkeypatch, lambda r: called.append(1) or
                     httpx.Response(200, content=b"GO"))
    keyed = _request(query=b"PlaySessionId=sess-alpha")
    plain = _request()
    _set(db, go_proto_enabled="true", go_proto_percent_session="100",
         go_proto_percent_stream="0",
         go_proto_base_url="http://go:18083")
    assert gp.maybe_forward_stream(keyed, _user(1), db) is not None
    assert gp.maybe_forward_stream(plain, _user(1), db) is None
    _set(db, go_proto_enabled="true", go_proto_percent_session="0",
         go_proto_percent_stream="100",
         go_proto_base_url="http://go:18083")
    assert gp.maybe_forward_stream(keyed, _user(1), db) is None
    assert gp.maybe_forward_stream(plain, _user(1), db) is not None
    assert len(called) == 2


# ---------------------------------------------------------------------------
# 字幕小响应端点：同判定、普通转发（走共享客户端）
# ---------------------------------------------------------------------------

def test_maybe_stream_small_shares_decision_uses_plain_forward(
        db, monkeypatch):
    stream_hits = []
    plain_hits = []

    def _stream_boom():
        stream_hits.append(1)
        return _mock_client(lambda r: httpx.Response(200, content=b"S"))

    monkeypatch.setattr(gp, "_get_stream_client", _stream_boom)
    _patch_go(monkeypatch, lambda r: plain_hits.append(1) or
              httpx.Response(200, content=b"WEBVTT"))
    _set(db, go_proto_enabled="true", go_proto_percent_stream="100",
         go_proto_base_url="http://go:18083")
    req = _request(path="/emby/Videos/abc/x/Subtitles/1/Stream.vtt")
    # 开关开：走普通转发（共享客户端），不碰 stream 专用客户端
    resp = gp.maybe_forward_stream_small(req, _user(1), db)
    assert resp is not None and resp.status_code == 200
    assert _collect(resp) == b"WEBVTT"
    assert plain_hits == [1] and stream_hits == []
    # 守卫与判定同大端点：user 缺失/开关关 → None
    assert gp.maybe_forward_stream_small(req, None, db) is None
    assert gp.maybe_forward_stream_small(None, _user(1), db) is None
    _set(db, go_proto_enabled="false", go_proto_percent_stream="100")
    assert gp.maybe_forward_stream_small(req, _user(1), db) is None
    assert plain_hits == [1]


def test_stream_small_two_state_fallback(db, monkeypatch):
    _set(db, go_proto_enabled="true", go_proto_percent_stream="100",
         go_proto_base_url="http://go:18083")
    req = _request(path="/emby/Videos/abc/x/Subtitles/1/Stream.vtt")

    def _connect(request):
        raise httpx.ConnectError("refused", request=request)
    _patch_go(monkeypatch, _connect)
    assert gp.maybe_forward_stream_small(req, _user(1), db) is None
    _patch_go(monkeypatch, lambda r: httpx.Response(500, content=b"x"))
    assert gp.maybe_forward_stream_small(req, _user(1), db) is None


# ---------------------------------------------------------------------------
# 挂点直调：File / Download / 字幕收口（开关关走本地、开走 Go）
# ---------------------------------------------------------------------------

def test_mounted_item_file_hook(db, monkeypatch):
    from fastapi import HTTPException

    from backend.emby_server import mount_routes

    _patch_stream_go(monkeypatch,
                     lambda r: httpx.Response(200, content=b"GO-FILE"))
    req = _request(path="/emby/Items/nope/File")
    # 开关关：走本地组装（条目不存在 → 本地 404），Go 零命中
    with pytest.raises(HTTPException) as exc:
        mount_routes.mounted_item_file("nope", req, _user(1), db)
    assert exc.value.status_code == 404
    # stream=100：Go 出字节，本地组装不执行
    _set(db, go_proto_enabled="true", go_proto_percent_stream="100",
         go_proto_base_url="http://go:18083")
    resp = mount_routes.mounted_item_file("nope", req, _user(1), db)
    assert resp.status_code == 200
    assert _collect(resp) == b"GO-FILE"


def test_download_item_hook(db, monkeypatch):
    from fastapi import HTTPException

    from backend.emby_server import media_routes

    _patch_stream_go(monkeypatch,
                     lambda r: httpx.Response(200, content=b"GO-DL"))
    req = _request(path="/emby/Items/nope/Download")
    with pytest.raises(HTTPException) as exc:
        media_routes.download_item("nope", req, _user(1), db)
    assert exc.value.status_code == 404
    _set(db, go_proto_enabled="true", go_proto_percent_stream="100",
         go_proto_base_url="http://go:18083")
    resp = media_routes.download_item("nope", req, _user(1), db)
    assert resp.status_code == 200
    assert _collect(resp) == b"GO-DL"


def test_serve_subtitle_hook(db, monkeypatch):
    from fastapi import HTTPException

    from backend.emby_server import stream_routes

    _patch_go(monkeypatch,
              lambda r: httpx.Response(200, content=b"WEBVTT-GO"))
    req = _request(path="/emby/Videos/nope/x/Subtitles/1/Stream.vtt")
    user = _user(1)
    # 开关关：本地组装（条目不存在 → 本地 404）
    with pytest.raises(HTTPException) as exc:
        stream_routes._serve_subtitle("nope", "1", "vtt", user, db,
                                      request=req)
    assert exc.value.status_code == 404
    # request 缺省（旧式直接调用）：stream=100 也恒不转发
    _set(db, go_proto_enabled="true", go_proto_percent_stream="100",
         go_proto_base_url="http://go:18083")
    with pytest.raises(HTTPException) as exc:
        stream_routes._serve_subtitle("nope", "1", "vtt", user, db)
    assert exc.value.status_code == 404
    # 带 request 且 stream=100：Go 组装
    resp = stream_routes._serve_subtitle("nope", "1", "vtt", user, db,
                                         request=req)
    assert resp.status_code == 200
    assert _collect(resp) == b"WEBVTT-GO"


# ---------------------------------------------------------------------------
# 真 router 端点矩阵（emby_router 生产形态，video_stream 本体与委派）
# ---------------------------------------------------------------------------

@pytest.fixture()
def wired(db, db_factory, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import backend.database as database
    from backend.database import get_db
    from backend.emby_server import api as emby_api
    from backend.emby_server.auth import get_play_user

    monkeypatch.setattr(database, "SessionLocal", db_factory)
    user = base_models.WebUser(
        username="g6user", password_hash="x", is_active=True,
        is_staff=True)
    db.add(user)
    lib = em.Library(guid="g6libguid", name="g6库",
                     collection_type="movies", is_enabled=True)
    db.add(lib)
    db.flush()
    item = em.MediaItem(
        guid="g6itemguid00000000000000000000", library_id=lib.id,
        item_type="movie", name="G6 Movie",
        file_path="mount://1/MoviePilot/电影/G6/G6.mkv",
        container="mkv", sort_name="G6 Movie",
        duration_ticks=600_000_000)
    db.add(item)
    db.commit()
    db.refresh(user)

    hits = []

    def handler(request):
        hits.append((request.method, request.url.path,
                     request.headers.get("range")))
        return httpx.Response(
            200, content=b"GO-PROTO",
            headers={"Content-Type": "video/x-matroska"})

    monkeypatch.setattr(gp, "_get_stream_client",
                        lambda: _mock_client(handler))
    monkeypatch.setattr(gp, "_get_client",
                        lambda: _mock_client(handler))
    app = FastAPI()
    app.include_router(emby_api.emby_router)
    app.dependency_overrides[get_play_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: db
    client = TestClient(app, raise_server_exceptions=False)
    return types.SimpleNamespace(
        client=client, hits=hits, user=user, item=item, db=db)


def test_router_default_off_zero_behavior_change(wired):
    c = wired.client
    g = wired.item.guid
    r = c.get(f"/emby/Videos/{g}/stream.mkv",
              headers={"X-Emby-Token": "t"})
    assert r.content != b"GO-PROTO"
    r = c.get(f"/emby/Videos/{g}/stream",
              headers={"X-Emby-Token": "t"})
    assert r.content != b"GO-PROTO"
    assert wired.hits == []


def test_router_stream_100_all_delegations_go(wired):
    _set(wired.db, go_proto_enabled="true",
         go_proto_percent_stream="100",
         go_proto_base_url="http://go:18083")
    c = wired.client
    g = wired.item.guid
    hdr = {"X-Emby-Token": "t"}
    # 主流（api.py 大写带后缀注册）与 stream_routes 容器后缀注册
    r = c.get(f"/emby/Videos/{g}/stream.mkv", headers=hdr)
    assert r.status_code == 200 and r.content == b"GO-PROTO"
    # 裸流（小写裸地址，容器校验后委派）
    r = c.get(f"/emby/videos/{g}/stream", headers=hdr)
    assert r.status_code == 200 and r.content == b"GO-PROTO"
    # 后缀组（api.py ext 注册）
    r = c.get(f"/Videos/{g}/stream.mp4", headers=hdr)
    assert r.status_code == 200 and r.content == b"GO-PROTO"
    # HLS 通配：stream.* 委派 video_stream；非 stream.* 仍本地 404
    r = c.get(f"/emby/Videos/{g}/stream.m3u8", headers=hdr)
    assert r.status_code == 200 and r.content == b"GO-PROTO"
    r = c.get(f"/emby/Videos/{g}/master.m3u8", headers=hdr)
    assert r.status_code == 404 and r.content != b"GO-PROTO"
    # Range 头经真 router 透传到 Go
    r = c.get(f"/emby/Videos/{g}/stream.mkv",
              headers={**hdr, "Range": "bytes=500-"})
    assert r.status_code == 200 and r.content == b"GO-PROTO"
    assert wired.hits[-1][2] == "bytes=500-"
    assert len(wired.hits) == 5


def test_router_other_slices_do_not_leak_into_stream(wired):
    """只开其余六片：流面仍走本地。"""
    _set(wired.db, go_proto_enabled="true",
         go_proto_percent_static="100", go_proto_percent_reads="100",
         go_proto_percent_writes="100", go_proto_percent_session="100",
         go_proto_percent_playback="100", go_proto_percent_auth="100",
         go_proto_base_url="http://go:18083")
    c = wired.client
    r = c.get(f"/emby/Videos/{wired.item.guid}/stream.mkv",
              headers={"X-Emby-Token": "t"})
    assert r.content != b"GO-PROTO"
    assert wired.hits == []


def test_router_stream_does_not_leak_into_other_slices(wired):
    """只开 stream：PlaybackInfo（playback 片）仍走本地。"""
    _set(wired.db, go_proto_enabled="true",
         go_proto_percent_stream="100",
         go_proto_base_url="http://go:18083")
    c = wired.client
    r = c.post(f"/emby/Items/{wired.item.guid}/PlaybackInfo",
               headers={"X-Emby-Token": "t"}, json={})
    assert r.content != b"GO-PROTO"
    assert wired.hits == []


def test_router_session_stickiness_both_directions(wired):
    """带 PlaySessionId 的流请求与上报面同侧：session=100/
    stream=0 → 带键走 Go、无键留本地；session=0/stream=100 →
    带键留本地、无键走 Go。"""
    c = wired.client
    g = wired.item.guid
    hdr = {"X-Emby-Token": "t"}
    _set(wired.db, go_proto_enabled="true",
         go_proto_percent_session="100", go_proto_percent_stream="0",
         go_proto_base_url="http://go:18083")
    r = c.get(f"/emby/Videos/{g}/stream.mkv?PlaySessionId=sess-alpha",
              headers=hdr)
    assert r.status_code == 200 and r.content == b"GO-PROTO"
    r = c.get(f"/emby/Videos/{g}/stream.mkv", headers=hdr)
    assert r.content != b"GO-PROTO"
    _set(wired.db, go_proto_enabled="true",
         go_proto_percent_session="0", go_proto_percent_stream="100",
         go_proto_base_url="http://go:18083")
    r = c.get(f"/emby/Videos/{g}/stream.mkv?PlaySessionId=sess-alpha",
              headers=hdr)
    assert r.content != b"GO-PROTO"
    r = c.get(f"/emby/Videos/{g}/stream.mkv", headers=hdr)
    assert r.status_code == 200 and r.content == b"GO-PROTO"
    assert len(wired.hits) == 2


def test_router_subtitle_and_download_hooks(wired):
    """字幕（普通转发）与 Download（stream 变体）经真 router
    抽样走 Go；开关关时字幕走本地 404。"""
    c = wired.client
    g = wired.item.guid
    hdr = {"X-Emby-Token": "t"}
    sub = f"/emby/Videos/{g}/ms1/Subtitles/0/Stream.vtt"
    r = c.get(sub, headers=hdr)
    assert r.status_code == 404 and r.content != b"GO-PROTO"
    _set(wired.db, go_proto_enabled="true",
         go_proto_percent_stream="100",
         go_proto_base_url="http://go:18083")
    r = c.get(sub, headers=hdr)
    assert r.status_code == 200 and r.content == b"GO-PROTO"
    r = c.get(f"/emby/Items/{g}/Download", headers=hdr)
    assert r.status_code == 200 and r.content == b"GO-PROTO"
    assert [h[1] for h in wired.hits] == [
        f"/emby/Videos/{g}/ms1/Subtitles/0/Stream.vtt",
        f"/emby/Items/{g}/Download",
    ]
