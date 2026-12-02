# -*- coding: utf-8 -*-
"""Go 协议面灰度开关接线（迁移第 5 步灰度接线 G7：auth 鉴权片）。

钉死口径（protocol-spec §5 认证行＋§10 第 3 条接线点、设计稿
§1.2 auth 行与 §6 G7 行）：

- 挂点只有两个：``authenticate_by_name`` 顶部（整端点切换，
  含 /emby 前缀与全小写别名）与 ``sessions_logout`` 顶部。
  GET /Sessions、Capabilities[/Full] 不接（无签发/令牌语义，
  G4 已逐条记录理由）。
- 判定两段式、**不设比例分桶**：总开关关 → 不进；auth 片
  有效比例 >= 100 → 全量段（与 user 无关）；其余为白名单段，
  按 user_id 命中 ``go_proto_allowlist`` 才进。percent_auth
  取 1–99 无任何效果。登录前无已鉴权用户：白名单段按已缓存
  body 的 Username 查名（emby_username/username 同口径）得
  user_id，解析/查名失败恒留 Python；Logout 按当前用户 id。
- 转发无回落：判定命中后任何传输失败（含连接失败）/Go 5xx
  一律回 502＋dispatched_unknown 打点，永不回 None 让 Python
  重跑签发（防双签）；4xx 权威透传（登录失败 401）。唯一回
  None 的是派发前「体未缓存不可转发」护栏（未派发、无双签
  可能）。
- 预读容错：判定只读已缓存 body、绝不触发读流——无 receive
  通道的直调 Request 不许抛 RuntimeError（G5 教训）。
"""
import asyncio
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


def _request(path="/emby/Users/AuthenticateByName", query=b"",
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


def _login_req(username=None, path="/emby/Users/AuthenticateByName"):
    body = None
    if username is not None:
        body = json.dumps(
            {"Username": username, "Pw": "secret"}).encode()
    return _request(path=path, body=body,
                    headers={"Content-Type": "application/json"})


def _mock_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def _collect(resp):
    body_iterator = getattr(resp, "body_iterator", None)
    if body_iterator is None:
        # JSONResponse 等非流式响应直接带 body 字节
        return resp.body or b""

    async def _run():
        chunks = []
        async for chunk in body_iterator:
            chunks.append(chunk)
        return b"".join(
            c if isinstance(c, bytes) else c.encode() for c in chunks)
    return asyncio.run(_run())


def _patch_go(monkeypatch, handler):
    monkeypatch.setattr(gp, "_get_client",
                        lambda: _mock_client(handler))


def _ok_handler(called):
    def handler(request):
        called.append((request.method, request.url.path))
        return httpx.Response(
            200, content=b"GO-PROTO",
            headers={"Content-Type": "text/plain"})
    return handler


def _mk_user(db, username, emby_username=None):
    user = base_models.WebUser(
        username=username, emby_username=emby_username,
        password_hash="x", is_active=True)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


# ---------------------------------------------------------------------------
# 两段判定（pick_go_proto_auth）
# ---------------------------------------------------------------------------

def test_auth_wired_and_key_names():
    assert "auth" in gp.SLICES
    assert "auth" in gp.WIRED_SLICES
    assert gp.KEY_GO_PROTO_PERCENT_AUTH == "go_proto_percent_auth"
    assert gp.DESCRIPTIONS[gp.KEY_GO_PROTO_PERCENT_AUTH]


def test_auth_default_off_without_rows(db):
    assert gp.pick_go_proto_auth(db, user_id=1) is False
    assert gp.pick_go_proto_auth(db) is False
    ok, base = gp.go_proto_auth_route(db, user_id=1)
    assert ok is False
    assert base == gp.GO_PROTO_BASE_URL_DEFAULT


def test_auth_master_switch_off_blocks_all_stages(db):
    _set(db, go_proto_enabled="false", go_proto_percent_auth="100",
         go_proto_allowlist="1")
    assert gp.pick_go_proto_auth(db, user_id=1) is False
    assert gp.pick_go_proto_auth(db) is False


def test_auth_percent_1_to_99_has_no_bucket_effect(db):
    # 比例不是分桶：99 也不按任何比例放行未在白名单的用户
    for pct in ("1", "50", "99"):
        _set(db, go_proto_enabled="true", go_proto_percent_auth=pct)
        assert gp.pick_go_proto_auth(db, user_id=1) is False, pct
        assert gp.pick_go_proto_auth(db) is False, pct
    # 白名单段内命中与比例无关（1 与 99 同效）
    _set(db, go_proto_enabled="true", go_proto_percent_auth="1",
         go_proto_allowlist="1")
    assert gp.pick_go_proto_auth(db, user_id=1) is True
    assert gp.pick_go_proto_auth(db, user_id=2) is False


def test_auth_full_stage_ignores_user(db):
    _set(db, go_proto_enabled="true", go_proto_percent_auth="100")
    assert gp.pick_go_proto_auth(db, user_id=1) is True
    # 全量段整端点切换：未知用户/无用户上下文同样进 Go
    assert gp.pick_go_proto_auth(db, user_id=None) is True
    assert gp.pick_go_proto_auth(db) is True


def test_auth_global_percent_inheritance_and_explicit_hold(db):
    # 沿模块通例：片键未配继承全局——全局 100 时 auth 也进全量段；
    # 显式配 0 可把 auth 单独停在白名单段。
    _set(db, go_proto_enabled="true", go_proto_percent="100")
    assert gp.pick_go_proto_auth(db, user_id=1) is True
    _set(db, go_proto_enabled="true", go_proto_percent="100",
         go_proto_percent_auth="0", go_proto_allowlist="2")
    assert gp.pick_go_proto_auth(db, user_id=1) is False
    assert gp.pick_go_proto_auth(db, user_id=2) is True


def test_auth_write_config_roundtrip(db):
    payload = gp.write_config(
        db, enabled=True, percent=0,
        slice_percents={"auth": 100}, allowlist=(3,),
        base_url="http://go-x:18083")
    db.commit()
    store.invalidate()
    assert payload["percent_by_slice"]["auth"] == 100
    assert gp.pick_go_proto_auth(db, user_id=9) is True


# ---------------------------------------------------------------------------
# 用户名解析与查名（白名单段的登录前判定材料）
# ---------------------------------------------------------------------------

def test_auth_username_from_cached_body():
    assert gp._auth_username_from_body(
        _login_req("  alice ")) == "alice"
    # 无缓存体/非 JSON/字段缺失或非串 → None，绝不触发读流
    assert gp._auth_username_from_body(_login_req(None)) is None
    assert gp._auth_username_from_body(
        _request(body=b"not-json")) is None
    assert gp._auth_username_from_body(
        _request(body=b'{"Username": 42}')) is None
    assert gp._auth_username_from_body(
        _request(body=b'{"Pw": "x"}')) is None
    assert gp._auth_username_from_body(
        _request(body=b'{"Username": "  "}')) is None


def test_auth_user_id_lookup_matches_login_caliber(db):
    user = _mk_user(db, "alice", emby_username="alice-emby")
    # 网站用户名与过渡接线名（emby_username）同口径命中同一行
    assert gp._auth_user_id_for_username(db, "alice") == user.id
    assert gp._auth_user_id_for_username(db, "alice-emby") == user.id
    assert gp._auth_user_id_for_username(db, "nobody") is None
    assert gp._auth_user_id_for_username(db, "") is None
    assert gp._auth_user_id_for_username(db, None) is None
    assert gp._auth_user_id_for_username(None, "alice") is None


# ---------------------------------------------------------------------------
# maybe_forward_auth：登录挂点（按 Username 判定）
# ---------------------------------------------------------------------------

def test_maybe_auth_login_allowlist_hit_and_miss(db, monkeypatch):
    user = _mk_user(db, "alice")
    _set(db, go_proto_enabled="true", go_proto_allowlist=str(user.id),
         go_proto_base_url="http://go:18083")
    called = []
    _patch_go(monkeypatch, _ok_handler(called))
    # 白名单内用户：走 Go，原始路径逐字转发
    resp = gp.maybe_forward_auth(_login_req("alice"), db)
    assert resp is not None
    assert _collect(resp) == b"GO-PROTO"
    assert called == [("POST", "/emby/Users/AuthenticateByName")]
    # 白名单外/未知用户：留 Python，Go 零新增命中
    assert gp.maybe_forward_auth(_login_req("mallory"), db) is None
    assert gp.maybe_forward_auth(_login_req("nobody"), db) is None
    # 无 Username 的畸形请求：留 Python（本体的空用户名桶口径）
    assert gp.maybe_forward_auth(_login_req(None), db) is None
    assert len(called) == 1


def test_maybe_auth_login_full_stage_forwards_unknown_user(
        db, monkeypatch):
    _set(db, go_proto_enabled="true", go_proto_percent_auth="100",
         go_proto_base_url="http://go:18083")
    called = []
    _patch_go(monkeypatch, _ok_handler(called))
    resp = gp.maybe_forward_auth(_login_req("nobody"), db)
    assert resp is not None
    assert _collect(resp) == b"GO-PROTO"
    assert len(called) == 1


def test_maybe_auth_off_by_default(db, monkeypatch):
    called = []
    _patch_go(monkeypatch, _ok_handler(called))
    assert gp.maybe_forward_auth(_login_req("alice"), db) is None
    assert gp.maybe_forward_auth(
        _request(path="/emby/Sessions/Logout", method="POST"),
        db, user=_user(1)) is None
    assert called == []


def test_maybe_auth_off_short_circuits_before_username_lookup(
        db, monkeypatch):
    """总开关关（含未配任何行）时先短路：不许查名——登录热路径
    在灰度关时不多一次 DB 查询，行为与接线前逐字一致。"""
    def _boom(session, username):
        raise AssertionError("开关关时不许查名")

    monkeypatch.setattr(gp, "_auth_user_id_for_username", _boom)
    assert gp.maybe_forward_auth(_login_req("alice"), db) is None
    _set(db, go_proto_enabled="false", go_proto_percent_auth="100")
    assert gp.maybe_forward_auth(_login_req("alice"), db) is None


# ---------------------------------------------------------------------------
# maybe_forward_auth：Logout 挂点（按当前用户 id 判定）
# ---------------------------------------------------------------------------

def test_maybe_auth_logout_by_user_id(db, monkeypatch):
    _set(db, go_proto_enabled="true", go_proto_allowlist="7",
         go_proto_base_url="http://go:18083")
    called = []
    _patch_go(monkeypatch, _ok_handler(called))
    req = _request(path="/emby/Sessions/Logout", method="POST",
                   headers={"Content-Length": "0"})
    resp = gp.maybe_forward_auth(req, db, user=_user(7))
    assert resp is not None
    assert _collect(resp) == b"GO-PROTO"
    assert called == [("POST", "/emby/Sessions/Logout")]
    assert gp.maybe_forward_auth(req, db, user=_user(8)) is None
    assert len(called) == 1
    # 全量段：任意用户都走 Go
    _set(db, go_proto_enabled="true", go_proto_percent_auth="100",
         go_proto_base_url="http://go:18083")
    assert gp.maybe_forward_auth(req, db, user=_user(8)) is not None
    assert len(called) == 2


# ---------------------------------------------------------------------------
# 无回落转发（forward_proto_auth）
# ---------------------------------------------------------------------------

def test_auth_forward_connect_error_is_502_never_none(db, monkeypatch):
    """与写片的关键区别：连接没建起来也**不**回 None——回落重跑
    签发会双签，明确 502 让客户端重试登录。"""
    _set(db, go_proto_enabled="true", go_proto_percent_auth="100",
         go_proto_base_url="http://go:18083")

    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    _patch_go(monkeypatch, handler)
    before = gp.counters()["dispatched_unknown"]
    resp = gp.maybe_forward_auth(_login_req("alice"), db)
    assert resp is not None
    assert resp.status_code == 502
    assert json.loads(_collect(resp)) == {"detail": "Bad Gateway"}
    assert gp.counters()["dispatched_unknown"] == before + 1


def test_auth_forward_read_timeout_is_502(db, monkeypatch):
    _set(db, go_proto_enabled="true", go_proto_percent_auth="100",
         go_proto_base_url="http://go:18083")

    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    _patch_go(monkeypatch, handler)
    before = gp.counters()["dispatched_unknown"]
    resp = gp.maybe_forward_auth(_login_req("alice"), db)
    assert resp is not None and resp.status_code == 502
    assert gp.counters()["dispatched_unknown"] == before + 1


def test_auth_forward_5xx_is_502_never_none(db, monkeypatch):
    _set(db, go_proto_enabled="true", go_proto_percent_auth="100",
         go_proto_base_url="http://go:18083")
    _patch_go(monkeypatch, lambda request: httpx.Response(
        500, content=b"go-boom"))
    before = gp.counters()["dispatched_unknown"]
    before_fb = gp.counters()["fallback_5xx"]
    resp = gp.maybe_forward_auth(_login_req("alice"), db)
    assert resp is not None and resp.status_code == 502
    assert gp.counters()["dispatched_unknown"] == before + 1
    # auth 的 5xx 不记回落（它从不回落）
    assert gp.counters()["fallback_5xx"] == before_fb


def test_auth_forward_401_is_authoritative_passthrough(db, monkeypatch):
    """登录失败 401 是 Go 按对拍口径给出的权威错误：原样透传，
    不回 502、更不回落 Python 再算一遍。"""
    _set(db, go_proto_enabled="true", go_proto_percent_auth="100",
         go_proto_base_url="http://go:18083")
    _patch_go(monkeypatch, lambda request: httpx.Response(
        401, content=b"", headers={"Content-Type": "text/plain"}))
    before = gp.counters()["hit"]
    resp = gp.maybe_forward_auth(_login_req("alice"), db)
    assert resp is not None and resp.status_code == 401
    assert _collect(resp) == b""
    assert gp.counters()["hit"] == before + 1


def test_auth_forward_unreadable_body_guard_returns_none(
        db, monkeypatch):
    """唯一回 None 的口：声明非空体又未缓存（派发前护栏，未派发
    无双签可能）。Go 零命中、不打 dispatched_unknown。"""
    _set(db, go_proto_enabled="true", go_proto_percent_auth="100",
         go_proto_base_url="http://go:18083")
    called = []
    _patch_go(monkeypatch, _ok_handler(called))
    req = _request(headers={"Content-Length": "42"}, method="POST")
    before = gp.counters()["dispatched_unknown"]
    assert gp.maybe_forward_auth(req, db) is None
    assert called == []
    assert gp.counters()["dispatched_unknown"] == before


def test_auth_preread_fault_tolerance_no_receive_channel(
        db, monkeypatch):
    """G5 教训回归：Request 无 receive 通道（既有测试直调
    handler 的形态）时，判定只读缓存、不触发读流——全量段下
    body 护栏回 None、零异常冒出。"""
    _set(db, go_proto_enabled="true", go_proto_percent_auth="100",
         go_proto_base_url="http://go:18083")
    called = []
    _patch_go(monkeypatch, _ok_handler(called))
    req = _request(headers={"Content-Length": "42"}, method="POST")
    assert not hasattr(req, "_body") or req._body is None
    assert gp.maybe_forward_auth(req, db) is None
    assert called == []


# ---------------------------------------------------------------------------
# 真 router 端点矩阵（emby_router 生产形态）
# ---------------------------------------------------------------------------

@pytest.fixture()
def wired(db, db_factory, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import backend.database as database
    from backend.database import get_db
    from backend.emby_server import api as emby_api
    # compat_routes 与 api 共用同一 emby_router 实例，import 才注册
    # （Sessions/Logout 在此模块），与 main.py 的装配同形。
    from backend.emby_server import compat_routes  # noqa: F401
    from backend.emby_server.auth import get_emby_user

    monkeypatch.setattr(database, "SessionLocal", db_factory)
    user = _mk_user(db, "g7user")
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
        client=client, hits=hits, user=user, db=db)


def _login(client, name="nobody", path="/emby/Users/AuthenticateByName"):
    return client.post(path, json={"Username": name, "Pw": "bad-pw"},
                       headers={"Content-Type": "application/json"})


def test_router_default_off_zero_behavior_change(wired):
    c = wired.client
    r = _login(c)
    # 本地组装：未知用户 401 空 body（对齐官方），绝不是 Go 的回话
    assert r.status_code == 401
    assert r.content == b""
    r = c.post("/emby/Sessions/Logout", headers={"X-Emby-Token": "t"})
    assert r.status_code == 200
    assert r.json() == {"success": True}
    assert wired.hits == []


def test_router_full_stage_login_all_registrations_go(wired):
    _set(wired.db, go_proto_enabled="true",
         go_proto_percent_auth="100",
         go_proto_base_url="http://go:18083")
    c = wired.client
    for path in ("/emby/Users/AuthenticateByName",
                 "/Users/AuthenticateByName",
                 "/emby/Users/authenticatebyname",
                 "/Users/authenticatebyname"):
        r = _login(c, path=path)
        assert r.status_code == 200 and r.content == b"GO-PROTO", path
    assert [h[1] for h in wired.hits] == [
        "/emby/Users/AuthenticateByName",
        "/Users/AuthenticateByName",
        "/emby/Users/authenticatebyname",
        "/Users/authenticatebyname",
    ]
    # Logout 同片同侧
    r = c.post("/emby/Sessions/Logout", headers={"X-Emby-Token": "t"})
    assert r.status_code == 200 and r.content == b"GO-PROTO"
    r = c.post("/Sessions/Logout", headers={"X-Emby-Token": "t"})
    assert r.status_code == 200 and r.content == b"GO-PROTO"


def test_router_allowlist_stage_login_by_username(wired):
    _set(wired.db, go_proto_enabled="true",
         go_proto_allowlist=str(wired.user.id),
         go_proto_base_url="http://go:18083")
    c = wired.client
    # 白名单内用户名 → Go（密码对错都由 Go 按对拍口径裁定）
    r = _login(c, name="g7user")
    assert r.status_code == 200 and r.content == b"GO-PROTO"
    # 白名单外/未知用户名 → 本地 401，Go 零新增命中
    r = _login(c, name="nobody")
    assert r.status_code == 401 and r.content == b""
    assert len(wired.hits) == 1
    # Logout 按当前用户 id：fixture 用户在白名单内 → Go
    r = c.post("/emby/Sessions/Logout", headers={"X-Emby-Token": "t"})
    assert r.status_code == 200 and r.content == b"GO-PROTO"
    assert len(wired.hits) == 2


def test_router_other_slices_do_not_leak_into_auth(wired):
    """只开其余五片：登录/登出仍走本地。"""
    _set(wired.db, go_proto_enabled="true",
         go_proto_percent_static="100", go_proto_percent_reads="100",
         go_proto_percent_writes="100", go_proto_percent_session="100",
         go_proto_percent_playback="100",
         go_proto_percent_auth="0",
         go_proto_base_url="http://go:18083")
    c = wired.client
    r = _login(c)
    assert r.status_code == 401 and r.content == b""
    r = c.post("/emby/Sessions/Logout", headers={"X-Emby-Token": "t"})
    assert r.status_code == 200 and r.json() == {"success": True}
    assert wired.hits == []
