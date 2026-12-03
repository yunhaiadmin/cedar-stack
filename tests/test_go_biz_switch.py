# -*- coding: utf-8 -*-
"""Go 业务面灰度开关接线（迁移第 6 步灰度接线 G8 第一片：
go_biz 网关框架补全＋plugins 分面接线）。

钉死口径：
- 无行＝全关（默认关是迁移的一键回滚点，不许漂移成默认开）；
- 通用族判定序：总开关 → 分面启用（未启用是硬门，白名单也
  不放行）→ user_id → 路径门 → 白名单优先于比例 → 按 user_id
  稳定分桶（md5("go_biz:{user_id}")，与 go_readapi 同数学）；
- 判定序写死：账本写面路径先查账本族、再查通用族——账本路径
  不落通用族（防同用户双边混写）；本片只立判定，账本转发
  （G11）未接前 maybe_forward 对账本判定一律返回 None；
- 回落口径：读面传输失败/5xx 回 None 回落、4xx 权威透传；
  写面仅未派发可回落，已派发结果未知回 502 不重发；
- plugins 分面拦截点（plugin_dispatch 两条分发路由）开关关时
  零行为变化：本地宿主分发与请求体解析逐字不变。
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

from backend import config_service
from backend import go_biz as gb
from backend import models as base_models
from backend.integrations import store


@pytest.fixture()
def db_factory():
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False},
        poolclass=StaticPool)
    base_models.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


@pytest.fixture()
def db(db_factory):
    session = db_factory()
    store.invalidate()
    yield session
    session.close()
    store.invalidate()


def _set(db, **values):
    config_service.save_config(db, values, schema="go_biz",
                               descriptions=gb.BIZ_DESCRIPTIONS)
    db.commit()
    store.invalidate()


def _set_ledger(db, **values):
    config_service.save_config(db, values, schema="go_ledger",
                               descriptions=gb.DESCRIPTIONS)
    db.commit()
    store.invalidate()


def _user(uid):
    return types.SimpleNamespace(id=uid)


def _request(path="/api/plugins/a.b/tickets", query=b"", headers=None,
             method="GET", body=None):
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


def _biz_all_on(db, user_allowlist=""):
    _set(db, go_biz_enabled="true", go_biz_percent="100",
         go_biz_allowlist_users=user_allowlist,
         go_biz_plugins_enabled="true", go_biz_account_enabled="true",
         go_biz_seek_enabled="true", go_biz_notify_enabled="true",
         go_biz_admin_enabled="true", go_biz_econ_enabled="true")


# ---------------------------------------------------------------------------
# 通用判定：默认关 / 回滚 / 分面硬门 / 白名单 / 路径门 / 分桶
# ---------------------------------------------------------------------------

def test_biz_disabled_by_default(db):
    assert gb.go_biz_enabled(db) is False
    assert gb.pick_go_biz(db, user_id=1, face="plugins",
                          path="/api/plugins/a/x") is False
    kind, _ = gb.go_biz_route(db, user_id=1, face="plugins",
                              path="/api/plugins/a/x", method="GET")
    assert kind == "python"


def test_biz_rollback_switch_off_overrides_all(db):
    _biz_all_on(db, user_allowlist="1")
    _set(db, go_biz_enabled="false")
    assert gb.pick_go_biz(db, user_id=1, face="plugins",
                          path="/api/plugins/a/x") is False


def test_biz_face_disabled_is_hard_gate(db):
    # 总开关开＋比例 100＋白名单命中，但 plugins 面未启用 → 不走。
    _set(db, go_biz_enabled="true", go_biz_percent="100",
         go_biz_allowlist_users="1")
    assert gb.pick_go_biz(db, user_id=1, face="plugins",
                          path="/api/plugins/a/x") is False
    # 不带 face 的通用判定不受分面门影响。
    assert gb.pick_go_biz(db, user_id=1, face=None,
                          path="/api/plugins/a/x") is True
    # 未知面名恒关。
    assert gb.go_biz_face_enabled(db, "nope") is False


def test_biz_allowlist_hit_beats_percent_zero(db):
    _set(db, go_biz_enabled="true", go_biz_percent="0",
         go_biz_allowlist_users="7, 9", go_biz_plugins_enabled="true")
    assert gb.pick_go_biz(db, user_id=7, face="plugins",
                          path="/api/plugins/a/x") is True
    assert gb.pick_go_biz(db, user_id=8, face="plugins",
                          path="/api/plugins/a/x") is False


def test_biz_anonymous_never_picked(db):
    _biz_all_on(db)
    assert gb.pick_go_biz(db, user_id=None, face="plugins",
                          path="/api/plugins/a/x") is False


def test_biz_path_scope_by_prefix_and_face_name(db):
    _set(db, go_biz_enabled="true", go_biz_percent="100",
         go_biz_plugins_enabled="true", go_biz_seek_enabled="true",
         go_biz_allowlist_paths="/api/plugins")
    assert gb.pick_go_biz(db, user_id=1, face="plugins",
                          path="/api/plugins/a/x") is True
    assert gb.pick_go_biz(db, user_id=1, face="seek",
                          path="/api/user/seek/x") is False
    # 条目写分面名时，该面任意路径可进。
    _set(db, go_biz_allowlist_paths="seek")
    assert gb.pick_go_biz(db, user_id=1, face="seek",
                          path="/api/user/seek/x") is True
    assert gb.pick_go_biz(db, user_id=1, face="plugins",
                          path="/api/plugins/a/x") is False


def test_biz_bucket_matches_md5_math_and_is_monotonic(db):
    for uid in (1, 7, 42, 1000):
        expect = int(hashlib.md5(
            f"go_biz:{uid}".encode("utf-8")).hexdigest()[:8], 16) % 100
        assert gb.bucket_for_user(uid) == expect
        assert gb.bucket_for_user(uid) == gb.bucket_for_user(uid)
    _set(db, go_biz_enabled="true", go_biz_plugins_enabled="true")
    picked_by_pct = []
    for pct in (0, 10, 25, 50, 75, 100):
        _set(db, go_biz_percent=str(pct))
        picked = {uid for uid in range(1, 201)
                  if gb.pick_go_biz(db, user_id=uid, face="plugins",
                                    path="/api/plugins/a/x")}
        picked_by_pct.append(picked)
    for smaller, bigger in zip(picked_by_pct, picked_by_pct[1:]):
        assert smaller <= bigger
    assert picked_by_pct[0] == set()
    assert len(picked_by_pct[-1]) == 200


def test_biz_percent_invalid_falls_back_to_zero(db):
    _set(db, go_biz_enabled="true", go_biz_plugins_enabled="true")
    # config_service 保存时会拦非法整数；这里直接落行模拟旁路
    # 写入的历史脏值，读侧必须回默认 0 而不是抛错。
    db.add(base_models.SystemConfig(key="go_biz_percent",
                                    value="abc"))
    db.commit()
    store.invalidate()
    assert gb.go_biz_percent(db) == 0
    assert gb.pick_go_biz(db, user_id=1, face="plugins",
                          path="/api/plugins/a/x") is False


def test_write_config_roundtrip(db):
    payload = gb.write_config(
        db, enabled=True, percent=25, allowlist_users=[3, 1],
        allowlist_paths=["plugins"], faces={"plugins": True},
        base_url="http://biz:18084")
    assert payload["enabled"] is True
    assert payload["percent"] == 25
    assert payload["allowlist_users"] == [1, 3]
    assert payload["allowlist_paths"] == ["plugins"]
    assert payload["faces"]["plugins"] is True
    assert payload["faces"]["econ"] is False
    assert payload["base_url"] == "http://biz:18084"
    with pytest.raises(ValueError):
        gb.write_config(db, enabled=True, percent=101)


# ---------------------------------------------------------------------------
# 判定序：账本路径先账本族、不落通用族
# ---------------------------------------------------------------------------

LEDGER_PATH = "/api/user/wallet/redeem"


def test_route_ledger_path_ledger_family_wins(db):
    _set_ledger(db, go_ledger_enabled="true",
                go_ledger_allowlist_users="7")
    _biz_all_on(db)
    kind, _ = gb.go_biz_route(db, user_id=7, face="econ",
                              path=LEDGER_PATH, method="POST")
    assert kind == "ledger"


def test_route_ledger_path_never_falls_to_generic(db):
    # 账本族未开（默认）＋通用族全开 → 账本路径仍走 Python，
    # 不许被通用分桶捞去 Go 造成同用户双边混写。
    _biz_all_on(db, user_allowlist="7")
    kind, _ = gb.go_biz_route(db, user_id=7, face="econ",
                              path=LEDGER_PATH, method="POST")
    assert kind == "python"
    # 账本总闸开但该用户不在账本白名单 → 同样 python（通用族
    # 白名单里有他也不行）。
    _set_ledger(db, go_ledger_enabled="true",
                go_ledger_allowlist_users="9")
    kind, _ = gb.go_biz_route(db, user_id=7, face="econ",
                              path=LEDGER_PATH, method="POST")
    assert kind == "python"


def test_route_non_ledger_path_uses_generic(db):
    _biz_all_on(db)
    kind, base = gb.go_biz_route(db, user_id=7, face="plugins",
                                 path="/api/plugins/a.b/tickets",
                                 method="GET")
    assert kind == "go"
    assert base == gb.GO_BIZ_BASE_URL_DEFAULT


def test_maybe_forward_ledger_kind_returns_none(db, monkeypatch):
    _set_ledger(db, go_ledger_enabled="true",
                go_ledger_allowlist_users="7")
    _biz_all_on(db)

    def _boom(*args, **kwargs):
        raise AssertionError("账本判定不许触发转发")

    monkeypatch.setattr(gb, "forward_biz", _boom)
    req = _request(path=LEDGER_PATH, method="POST",
                   headers={"Content-Length": "0"})
    assert gb.maybe_forward_biz(req, _user(7), db,
                                face="econ") is None


# ---------------------------------------------------------------------------
# 账本全量标记 "*"（G11 全量翻闸：名单含 "*" ＝任何可归属用户走 Go）
# ---------------------------------------------------------------------------

def test_ledger_allowlist_star_matches_any_user(db):
    _set_ledger(db, go_ledger_enabled="true",
                go_ledger_allowlist_users="*")
    assert gb.ledger_go_enabled_for(db, 7) is True
    # 名单里没有的新用户同样命中（补新注册用户回落 Python 的口子）。
    assert gb.ledger_go_enabled_for(db, 999999) is True


def test_ledger_allowlist_star_mixed_with_ids(db):
    _set_ledger(db, go_ledger_enabled="true",
                go_ledger_allowlist_users="9, *")
    assert gb.ledger_go_enabled_for(db, 7) is True
    assert gb.ledger_go_enabled_for(db, 9) is True


def test_ledger_allowlist_star_none_user_still_python(db):
    # "*" 只放行可归属写；user_id 为 None（不可归属）恒走 Python。
    _set_ledger(db, go_ledger_enabled="true",
                go_ledger_allowlist_users="*")
    assert gb.ledger_go_enabled_for(db, None) is False


def test_ledger_allowlist_empty_still_fail_closed(db):
    _set_ledger(db, go_ledger_enabled="true",
                go_ledger_allowlist_users="")
    assert gb.ledger_go_enabled_for(db, 7) is False


def test_ledger_allowlist_star_master_off(db):
    # 总闸关时 "*" 不生效（回滚仍是关总闸一键回 Python）。
    _set_ledger(db, go_ledger_enabled="false",
                go_ledger_allowlist_users="*")
    assert gb.ledger_go_enabled_for(db, 7) is False


def test_route_ledger_path_star_full_switch(db):
    _set_ledger(db, go_ledger_enabled="true",
                go_ledger_allowlist_users="*")
    _biz_all_on(db)
    kind, _ = gb.go_biz_route(db, user_id=424242, face="econ",
                              path=LEDGER_PATH, method="POST")
    assert kind == "ledger"


# ---------------------------------------------------------------------------
# 转发回落：读面二态
# ---------------------------------------------------------------------------

def test_read_forward_2xx_passthrough():
    def handler(request):
        return httpx.Response(
            200, content=b'{"ok":true}',
            headers={"Content-Type": "application/json"})

    resp = gb.forward_biz_read(_request(), base_url="http://go:18084",
                               face="plugins",
                               client=_mock_client(handler))
    assert resp is not None
    assert resp.status_code == 200
    assert _collect(resp) == b'{"ok":true}'


def test_read_forward_4xx_is_authoritative():
    def handler(request):
        return httpx.Response(404, content=b'{"detail":"no route"}',
                              headers={"Content-Type": "application/json"})

    resp = gb.forward_biz_read(_request(), base_url="http://go:18084",
                               face="plugins",
                               client=_mock_client(handler))
    assert resp is not None
    assert resp.status_code == 404
    assert _collect(resp) == b'{"detail":"no route"}'


def test_read_forward_5xx_falls_back():
    before = gb.counters()["fallback_5xx"]

    def handler(request):
        return httpx.Response(500, content=b"boom")

    resp = gb.forward_biz_read(_request(), base_url="http://go:18084",
                               face="plugins",
                               client=_mock_client(handler))
    assert resp is None
    assert gb.counters()["fallback_5xx"] == before + 1


def test_read_forward_connect_error_falls_back():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    resp = gb.forward_biz_read(_request(), base_url="http://go:18084",
                               face="plugins",
                               client=_mock_client(handler))
    assert resp is None


# ---------------------------------------------------------------------------
# 转发回落：写面三态
# ---------------------------------------------------------------------------

def _write_request(body=b'{"x":1}'):
    return _request(method="POST",
                    headers={"Content-Type": "application/json",
                             "Authorization": "Bearer tok"},
                    body=body)


def test_write_forward_2xx_passthrough_with_body():
    seen = {}

    def handler(request):
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["body"] = request.content
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(
            200, content=b'{"done":true}',
            headers={"Content-Type": "application/json"})

    req = _request(path="/api/plugins/a.b/tickets", query=b"a=1",
                   method="POST",
                   headers={"Content-Type": "application/json",
                            "Authorization": "Bearer tok"},
                   body=b'{"x":1}')
    resp = gb.forward_biz_write(req, base_url="http://go:18084",
                                face="plugins",
                                client=_mock_client(handler))
    assert resp is not None
    assert resp.status_code == 200
    assert _collect(resp) == b'{"done":true}'
    assert seen["method"] == "POST"
    assert seen["url"] == "http://go:18084/api/plugins/a.b/tickets?a=1"
    assert seen["body"] == b'{"x":1}'
    assert seen["auth"] == "Bearer tok"


def test_write_forward_4xx_is_authoritative():
    def handler(request):
        return httpx.Response(403, content=b'{"detail":"forbidden"}',
                              headers={"Content-Type": "application/json"})

    resp = gb.forward_biz_write(
        _write_request(), base_url="http://go:18084", face="plugins",
        client=_mock_client(handler))
    assert resp is not None
    assert resp.status_code == 403
    assert _collect(resp) == b'{"detail":"forbidden"}'


def test_write_forward_5xx_is_dispatched_unknown_502():
    before = gb.counters()["dispatched_unknown"]

    def handler(request):
        return httpx.Response(500, content=b"boom")

    resp = gb.forward_biz_write(
        _write_request(), base_url="http://go:18084", face="plugins",
        client=_mock_client(handler))
    # 不是 None（不回落 Python 重跑），而是 502 待对账
    assert resp is not None
    assert resp.status_code == 502
    assert resp.body == b'{"detail":"Bad Gateway"}'
    assert gb.counters()["dispatched_unknown"] == before + 1


def test_write_forward_connect_error_falls_back():
    def handler(request):
        raise httpx.ConnectError("refused", request=request)

    resp = gb.forward_biz_write(
        _write_request(), base_url="http://go:18084", face="plugins",
        client=_mock_client(handler))
    assert resp is None


def test_write_forward_pool_timeout_falls_back():
    def handler(request):
        raise httpx.PoolTimeout("full", request=request)

    resp = gb.forward_biz_write(
        _write_request(), base_url="http://go:18084", face="plugins",
        client=_mock_client(handler))
    assert resp is None


def test_write_forward_read_timeout_is_dispatched_unknown():
    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    resp = gb.forward_biz_write(
        _write_request(), base_url="http://go:18084", face="plugins",
        client=_mock_client(handler))
    assert resp is not None
    assert resp.status_code == 502


def test_write_forward_unreadable_body_falls_back():
    # 声明了非空体但 Starlette 未缓存 → 未派发，回落留 Python。
    req = _request(method="POST", headers={"Content-Length": "5"})
    resp = gb.forward_biz_write(req, base_url="http://go:18084",
                                face="plugins",
                                client=_mock_client(
                                    lambda r: httpx.Response(200)))
    assert resp is None


def test_undispatched_classification():
    req = httpx.Request("POST", "http://go:18084/x")
    assert gb._is_undispatched_transport(
        httpx.ConnectError("x", request=req)) is True
    assert gb._is_undispatched_transport(
        httpx.ConnectTimeout("x", request=req)) is True
    assert gb._is_undispatched_transport(
        httpx.PoolTimeout("x", request=req)) is True
    assert gb._is_undispatched_transport(
        httpx.ReadTimeout("x", request=req)) is False
    assert gb._is_undispatched_transport(
        httpx.ReadError("x", request=req)) is False


def test_forward_biz_dispatches_by_method():
    def handler(request):
        return httpx.Response(500, content=b"boom")

    # GET → 读面：5xx 回落 None
    assert gb.forward_biz(_request(method="GET"),
                          base_url="http://go:18084", face="plugins",
                          client=_mock_client(handler)) is None
    # POST → 写面：5xx 回 502 不回落
    resp = gb.forward_biz(_write_request(), base_url="http://go:18084",
                          face="plugins", client=_mock_client(handler))
    assert resp is not None and resp.status_code == 502


# ---------------------------------------------------------------------------
# maybe_forward 入口 guards
# ---------------------------------------------------------------------------

def test_maybe_forward_guards(db, monkeypatch):
    sentinel = object()
    monkeypatch.setattr(gb, "forward_biz", lambda *a, **k: sentinel)
    req = _request()
    assert gb.maybe_forward_biz(None, _user(1), db,
                                face="plugins") is None
    assert gb.maybe_forward_biz(req, None, db, face="plugins") is None
    assert gb.maybe_forward_biz(
        req, types.SimpleNamespace(), db, face="plugins") is None
    # 全关：未命中 → None（不触发转发）
    assert gb.maybe_forward_biz(req, _user(1), db,
                                face="plugins") is None
    # 全开：命中 → 转发结果原样返回
    _biz_all_on(db)
    assert gb.maybe_forward_biz(req, _user(1), db,
                                face="plugins") is sentinel


# ---------------------------------------------------------------------------
# plugins 分面接线：开关关零行为变化 / 开后走 Go 不落本地分发
# ---------------------------------------------------------------------------

def _plugins_app(db, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.api import plugin_dispatch
    from backend.api.admin_core import get_current_admin
    from backend.api.user import get_current_user
    from backend.database import get_db

    calls = []

    def fake_dispatch(db_, plugin_id, surface, method, path,
                      query=None, body=None, user_info=None):
        calls.append({"plugin_id": plugin_id, "surface": surface,
                      "method": method, "path": path, "body": body})
        return 200, {"local": True, "plugin": plugin_id, "body": body}

    monkeypatch.setattr(plugin_dispatch.plugin_host, "dispatch",
                        fake_dispatch)
    monkeypatch.setattr(plugin_dispatch, "_audit_admin_dispatch",
                        lambda *a, **k: None)
    app = FastAPI()
    app.include_router(plugin_dispatch.user_router)
    app.include_router(plugin_dispatch.admin_router)
    app.dependency_overrides[get_current_user] = lambda: types.SimpleNamespace(
        id=7, username="u7")
    app.dependency_overrides[get_current_admin] = lambda: types.SimpleNamespace(
        id=1, username="root")
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app, raise_server_exceptions=False), calls


def test_plugins_wiring_off_is_local_dispatch(db, monkeypatch):
    client, calls = _plugins_app(db, monkeypatch)
    resp = client.post("/api/plugins/a.b/tickets",
                       json={"title": "hi"})
    assert resp.status_code == 200
    assert resp.json()["local"] is True
    # 请求体解析逐字不变（新增的原始体缓存不影响 _read_body）。
    assert calls[0]["body"] == {"title": "hi"}
    resp = client.get("/api/admin/plugins/a.b/ext/panel")
    assert resp.status_code == 200
    assert resp.json()["local"] is True
    assert calls[1]["surface"] == "admin"


def test_plugins_wiring_on_goes_go(db, monkeypatch):
    from starlette.responses import JSONResponse

    client, calls = _plugins_app(db, monkeypatch)
    _biz_all_on(db)
    monkeypatch.setattr(
        gb, "forward_biz",
        lambda *a, **k: JSONResponse({"go": True}, status_code=200))
    resp = client.post("/api/plugins/a.b/tickets",
                       json={"title": "hi"})
    assert resp.status_code == 200
    assert resp.json() == {"go": True}
    resp = client.get("/api/plugins/a.b/tickets")
    assert resp.json() == {"go": True}
    resp = client.get("/api/admin/plugins/a.b/ext/panel")
    assert resp.json() == {"go": True}
    # 本地宿主分发一次都没落。
    assert calls == []
