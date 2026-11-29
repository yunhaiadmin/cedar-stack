"""外部服务 MoviePilot 改 key-only（只填 API 密钥，不再用用户名/密码换 JWT）。

口径（用户 2026-11-27 定、2026-11-29 令开工）：
- ``moviepilot.subscribe`` 只带 ``X-Api-Key`` 请求头建订阅，不再登录换 JWT；
- 无密钥时明确失败（不发请求、不假成功）；
- ``servers.push_media_seek`` / ``probe_server`` 从外部服务 config 的
  ``api_token`` 字段取密钥（老配置的 ``api_key`` 只读兼容）；
- 管理端校验：moviepilot 只认 url + api_token，用户名/密码不再算凭据；
- ``api_token`` 是密钥字段：回显脱敏、编辑留空 = 不改。
密钥一律用假值，绝不出现真密钥。
"""

import asyncio
import inspect
import json
import os

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

from backend import models, moviepilot, servers  # noqa: E402

FAKE_TOKEN = "fake-token-for-tests-only"


# ---------------- moviepilot 客户端本体 ----------------

class _Resp:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body if body is not None else {
            "success": True, "message": "新增订阅成功", "data": {"id": 42}}

    def json(self):
        return self._body


def _fake_client(monkeypatch, resp, captured):
    import httpx

    class _Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None, headers=None):
            captured["url"] = url
            captured["payload"] = json
            captured["headers"] = headers or {}
            return resp

    monkeypatch.setattr(httpx, "AsyncClient", _Client)


def test_subscribe_uses_api_key_header_only(monkeypatch):
    captured = {}
    _fake_client(monkeypatch, _Resp(), captured)
    result = asyncio.run(moviepilot.subscribe(
        "http://mp.local:3000", api_token=FAKE_TOKEN,
        name="某剧", year="2024", mtype="电视剧", season=0))
    assert result["ok"] is True
    assert result["id"] == 42
    assert captured["url"].endswith("/api/v1/subscribe/")
    assert captured["headers"].get("X-Api-Key") == FAKE_TOKEN
    assert "Authorization" not in captured["headers"]
    assert captured["payload"]["name"] == "某剧"
    assert captured["payload"]["season"] == 0  # 特别篇不能被 falsy 吞掉


def test_subscribe_without_token_fails_without_request(monkeypatch):
    import httpx

    def _boom(*a, **kw):
        raise AssertionError("没有密钥时不许发请求")

    monkeypatch.setattr(httpx, "AsyncClient", _boom)
    result = asyncio.run(moviepilot.subscribe(
        "http://mp.local:3000", api_token="", name="某剧"))
    assert result["ok"] is False
    assert "API 密钥" in result["message"]


def test_subscribe_401_reports_key_problem(monkeypatch):
    captured = {}
    _fake_client(monkeypatch, _Resp(status_code=401, body={}), captured)
    result = asyncio.run(moviepilot.subscribe(
        "http://mp.local:3000", api_token=FAKE_TOKEN, name="某剧"))
    assert result["ok"] is False
    assert "密钥" in result["message"]


def test_no_jwt_login_left():
    """用户名/密码换 JWT 的老路必须摘干净。"""
    assert not hasattr(moviepilot, "login")
    for fn in (moviepilot.subscribe, moviepilot.probe):
        params = inspect.signature(fn).parameters
        assert "api_token" in params
        assert "username" not in params
        assert "password" not in params
    src = inspect.getsource(moviepilot)
    assert "access-token" not in src
    assert "Bearer" not in src


def test_probe_requires_key():
    result = asyncio.run(moviepilot.probe("http://mp.local:3000", api_token=""))
    assert result["ok"] is False
    assert result["can_query"] is False
    assert result["can_subscribe"] is False
    assert "API 密钥" in result["message"]


def test_probe_with_key_can_query_and_subscribe(monkeypatch):
    async def fake_list(base_url, api_key, timeout=15.0):
        assert api_key == FAKE_TOKEN
        return {"ok": True, "items": [{}, {}, {}], "message": ""}

    monkeypatch.setattr(moviepilot, "list_subscribes", fake_list)
    result = asyncio.run(moviepilot.probe(
        "http://mp.local:3000", api_token=FAKE_TOKEN))
    assert result["ok"] is True
    assert result["can_query"] is True
    assert result["can_subscribe"] is True
    assert result["subscribe_count"] == 3


# ---------------- servers 层接线 ----------------

def test_probe_server_moviepilot_passes_api_token(monkeypatch):
    captured = {}

    async def fake_probe(url, **kwargs):
        captured.update(kwargs)
        return {"ok": True, "message": "ok"}

    monkeypatch.setattr(servers.moviepilot, "probe", fake_probe)
    result = asyncio.run(servers.probe_server(
        "moviepilot", "http://mp.local:3000",
        {"api_token": FAKE_TOKEN, "username": "u", "password": "p"}))
    assert result["ok"] is True
    assert captured.get("api_token") == FAKE_TOKEN
    assert "username" not in captured
    assert "password" not in captured


@pytest.fixture()
def db(tmp_path):
    """文件库：push_media_seek 把同步查库下放线程池，内存库连接跨不了线程。"""
    engine = create_engine(
        f"sqlite:///{tmp_path / 'mp_key.db'}",
        connect_args={"check_same_thread": False},
    )
    models.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()
    engine.dispose()


def test_push_media_seek_passes_api_token(db, monkeypatch):
    row = models.RemoteServer(
        name="MoviePilot", kind="moviepilot", url="http://mp.local:3000",
        config=json.dumps({"api_token": FAKE_TOKEN, "save_path": "/downloads"}),
        is_enabled=True, last_check_ok=True,
    )
    db.add(row)
    user = models.WebUser(username="seeker", password_hash="x", is_active=True)
    db.add(user)
    db.commit()
    db.refresh(user)
    request = models.MovieRequest(
        user_id=user.id, movie_name="某片", year="2024", type="movie",
        season="", status="pending")
    db.add(request)
    db.commit()
    db.refresh(request)

    calls = []

    async def fake_subscribe(url, **kwargs):
        calls.append(kwargs)
        return {"ok": True, "message": "新增订阅成功", "id": 9}

    monkeypatch.setattr(servers.moviepilot, "subscribe", fake_subscribe)
    result = asyncio.run(servers.push_media_seek(db, request, "moviepilot"))
    assert result["ok"] is True
    assert len(calls) == 1
    assert calls[0].get("api_token") == FAKE_TOKEN
    assert "username" not in calls[0]
    assert "password" not in calls[0]


# ---------------- 管理端校验与字段元数据 ----------------

def test_missing_required_moviepilot_key_only():
    from backend.api.servers import _missing_required

    assert _missing_required("moviepilot", "http://mp.local:3000", {}) is not None
    # 只填用户名/密码不再算数
    assert _missing_required(
        "moviepilot", "http://mp.local:3000",
        {"username": "u", "password": "p"}) is not None
    assert _missing_required(
        "moviepilot", "http://mp.local:3000",
        {"api_token": FAKE_TOKEN}) is None
    # 其他种类不受影响
    assert _missing_required("qbittorrent", "http://qb.local:8080", {}) is not None
    assert _missing_required(
        "qbittorrent", "http://qb.local:8080", {"username": "u"}) is None


def test_moviepilot_kind_fields_key_only():
    meta = servers.kind_meta("moviepilot")
    keys = [f["key"] for f in meta["fields"]]
    assert keys == ["api_token", "save_path"]
    field = meta["fields"][0]
    assert field["type"] == "password"
    assert field["secret"] is True
    assert "api_token" in servers.secret_keys("moviepilot")
    assert "api_token" in servers.known_keys("moviepilot")


def test_api_token_masked_and_blank_edit_keeps_old():
    class _Server:
        kind = "moviepilot"
        id = 2
        config = json.dumps({"api_token": FAKE_TOKEN, "save_path": "/downloads"})

    public, present = servers.mask_config(_Server())
    assert FAKE_TOKEN not in json.dumps(public)
    assert "api_token" in present
    assert public.get("save_path") == "/downloads"

    merged = servers.merge_config(_Server(), {"api_token": ""})
    assert merged["api_token"] == FAKE_TOKEN  # 留空 = 不改
    merged = servers.merge_config(_Server(), {"api_token": "another-fake"})
    assert merged["api_token"] == "another-fake"
