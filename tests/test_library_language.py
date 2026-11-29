"""库级元数据/海报语言专项（NovaEmby 借鉴清单第 2 项，2026-11-29 用户亲点）。

口径：
- ``emby_libraries`` 库级三项：metadata_language / poster_language /
  poster_textless_first；NULL / 关 ＝ 跟随全局（现行行为逐字不变）。
- 解析层「库级优先、全局兜底」：库值合法才用库值，缺失/非法一律回落全局。
- 客户端显式 lang 参数：details/search/batch 按指定语言取数与组织缓存键。
- 无文字优先：开关开时，无文字海报（iso_639_1 为空）排到最前再取第一张；
  images 在「跟随系统」口径下也要为无文字优先单独发一次 null 语言请求。
- 管理端建库/改库/列表回显三字段；非法语言值拒绝（400）。
- 存量条目不回溯：本文件只验新刮/补图读取链，不验任何批量重刮。
"""
import os
from types import SimpleNamespace

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend import models
from backend.emby_server import models as em
from backend.emby_server import tmdb as tmdb_mod
from backend.integrations import store


@pytest.fixture()
def db(monkeypatch):
    monkeypatch.delenv("TMDB_LANGUAGE", raising=False)
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    models.Base.metadata.create_all(engine)
    em.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    store.invalidate()
    tmdb_mod.invalidate_language()
    tmdb_mod.invalidate_library_language()
    yield session
    store.invalidate()
    tmdb_mod.invalidate_language()
    tmdb_mod.invalidate_library_language()
    session.close()


def _set_global(db, key, value):
    db.add(models.SystemConfig(key=key, value=value))
    db.commit()
    store.invalidate()
    tmdb_mod.invalidate_language()


def _library(db, **kw):
    import uuid

    lib = em.Library(guid=uuid.uuid4().hex[:32],
                     name=kw.pop("name", "测试库"), **kw)
    db.add(lib)
    db.commit()
    db.refresh(lib)
    return lib


# ==================== 解析层：库级优先、全局兜底 ====================

def test_library_metadata_language_overrides_global(db):
    _set_global(db, "tmdb_preferred_language", "en-US")
    lib = _library(db, metadata_language="ja-JP")
    plain = _library(db, name="普通库")
    assert tmdb_mod.preferred_language_for_library(db, lib.id) == "ja-JP"
    assert tmdb_mod.preferred_language_for_library(db, plain.id) == "en-US"


def test_library_metadata_language_null_and_missing_fall_back(db):
    _set_global(db, "tmdb_preferred_language", "en-US")
    lib = _library(db, metadata_language=None)
    assert tmdb_mod.preferred_language_for_library(db, lib.id) == "en-US"
    # 不存在的库 / 无库 id 同样回落全局，不许抛错
    assert tmdb_mod.preferred_language_for_library(db, 999999) == "en-US"
    assert tmdb_mod.preferred_language_for_library(db, None) == "en-US"


def test_library_metadata_language_invalid_falls_back(db):
    _set_global(db, "tmdb_preferred_language", "en-US")
    lib = _library(db, metadata_language="xx-YY")
    assert tmdb_mod.preferred_language_for_library(db, lib.id) == "en-US"


def test_library_poster_language_overrides_and_falls_back(db):
    _set_global(db, "tmdb_poster_language", "original")
    lib = _library(db, poster_language="zh-CN")
    plain = _library(db, name="普通库")
    assert tmdb_mod.poster_language_for_library(db, lib.id) == "zh-CN"
    assert tmdb_mod.poster_language_for_library(db, plain.id) == "original"


def test_library_poster_language_invalid_falls_back(db):
    _set_global(db, "tmdb_poster_language", "original")
    lib = _library(db, poster_language="fr-FR")
    assert tmdb_mod.poster_language_for_library(db, lib.id) == "original"


def test_library_poster_textless_first_flag(db):
    lib = _library(db, poster_textless_first=True)
    plain = _library(db, name="普通库")
    assert tmdb_mod.library_poster_textless_first(db, lib.id) is True
    assert tmdb_mod.library_poster_textless_first(db, plain.id) is False
    assert tmdb_mod.library_poster_textless_first(db, None) is False


def test_library_language_settings_invalidated_on_save(db):
    lib = _library(db, metadata_language="ja-JP")
    assert tmdb_mod.preferred_language_for_library(db, lib.id) == "ja-JP"
    lib.metadata_language = "en-US"
    db.commit()
    tmdb_mod.invalidate_library_language(lib.id)
    assert tmdb_mod.preferred_language_for_library(db, lib.id) == "en-US"


# ==================== 客户端：显式语言参数 ====================

def test_details_honours_explicit_lang(db, monkeypatch):
    client = tmdb_mod.TmdbClient()
    monkeypatch.setattr(tmdb_mod, "preferred_language", lambda db=None: "en-US")
    monkeypatch.setattr(tmdb_mod.tmdb_cache, "load_details",
                        lambda *a, **k: (False, None))
    monkeypatch.setattr(tmdb_mod.tmdb_cache, "save_details",
                        lambda *a, **k: None)
    seen = {}

    def fake_get_with_status(path, params=None):
        seen["path"] = path
        seen["params"] = dict(params or {})
        return {"id": 9, "title": "T", "credits": {"cast": []}}, 200

    monkeypatch.setattr(client, "_get_with_status", fake_get_with_status)
    out = client.details("9", "movie", lang="ja-JP")
    assert out and out["id"] == 9
    assert seen["params"]["language"] == "ja-JP"

    out2 = client.details("10", "movie")
    assert out2 and out2["id"] == 9
    assert seen["params"]["language"] == "en-US"  # 不传 lang ＝现行全局口径


def test_search_chain_starts_with_explicit_lang(db, monkeypatch):
    client = tmdb_mod.TmdbClient()
    seen = []

    def fake_search_raw(query, year, kind, lang=None):
        seen.append(lang)
        if lang == "en-US":
            return [{"id": 42, "title": query, "name": query}]
        return []

    monkeypatch.setattr(client, "_search_raw", fake_search_raw)
    hit = client.search("Inception", 2010, "movie", lang="en-US")
    assert hit and hit["id"] == 42
    assert seen[0] == "en-US"  # 链首必须是指定语言


def test_batch_details_and_search_pass_lang(db, monkeypatch):
    client = tmdb_mod.TmdbClient()
    d_calls = []
    s_calls = []

    def fake_details(tid, kind, lang=None):
        d_calls.append((tid, kind, lang))
        return {"id": int(tid)}

    def fake_search(name, year, kind, lang=None):
        s_calls.append((name, year, kind, lang))
        return {"id": 7}

    monkeypatch.setattr(client, "details", fake_details)
    monkeypatch.setattr(client, "search", fake_search)
    out = client.batch_details([("101", "movie", "ja-JP"), ("102", "movie")])
    assert out[0]["id"] == 101
    assert ("101", "movie", "ja-JP") in d_calls
    assert ("102", "movie", None) in d_calls

    hits = client.batch_search([("X", 2000, "movie", "ja-JP"), ("Y", 2001, "movie")])
    assert hits[0]["id"] == 7
    assert ("X", 2000, "movie", "ja-JP") in s_calls
    assert ("Y", 2001, "movie", None) in s_calls


# ==================== 海报：库级偏好与无文字优先 ====================

def _stub_image_fetch(monkeypatch, client):
    monkeypatch.setattr(tmdb_mod.tmdb_cache, "load_details",
                        lambda *a, **k: (False, None))
    monkeypatch.setattr(tmdb_mod.tmdb_cache, "save_details",
                        lambda *a, **k: None)
    seen = {}

    def fake_get(path, params=None):
        seen["path"] = path
        seen["params"] = dict(params or {})
        return {"posters": [], "backdrops": []}

    monkeypatch.setattr(client, "_get", fake_get)
    return seen


def test_images_with_language_library_pref_overrides_global_system(db, monkeypatch):
    client = tmdb_mod.TmdbClient()
    monkeypatch.setattr(tmdb_mod, "poster_language", lambda db=None: "system")
    seen = _stub_image_fetch(monkeypatch, client)
    # 全局是 system（默认不额外取图），但库级指定 original → 必须发请求
    out = client.images_with_language(55, "movie", poster_pref="original")
    assert out is not None
    assert seen["params"]["include_image_language"] == "en,null"
    # 不带库级偏好时维持现行：system 口径直接返回 None、不发请求
    seen.clear()
    assert client.images_with_language(56, "movie") is None
    assert "path" not in seen


def test_images_with_language_textless_requests_null_language(db, monkeypatch):
    client = tmdb_mod.TmdbClient()
    monkeypatch.setattr(tmdb_mod, "poster_language", lambda db=None: "system")
    seen = _stub_image_fetch(monkeypatch, client)
    out = client.images_with_language(57, "movie", textless_first=True)
    assert out is not None
    assert seen["params"]["include_image_language"] == "null"


def test_apply_images_textless_first_prefers_textless_poster():
    def _item():
        return SimpleNamespace(poster_path=None, primary_image_url=None,
                               backdrop_path=None, backdrop_image_url=None,
                               metadata_source=None)

    data = {"poster_path": "/default.jpg"}
    images = {"posters": [
        {"file_path": "/zh.jpg", "iso_639_1": "zh"},
        {"file_path": "/textless.jpg", "iso_639_1": None},
    ]}
    item = _item()
    tmdb_mod.tmdb_client.apply_images(item, data, images_lang=images,
                                      textless_first=True)
    assert "textless.jpg" in (item.primary_image_url or item.poster_path or "")

    item2 = _item()
    tmdb_mod.tmdb_client.apply_images(item2, data, images_lang=images)
    assert "zh.jpg" in (item2.primary_image_url or item2.poster_path or "")


def test_pick_primary_poster_ordering():
    posters = [
        {"file_path": "/a.jpg", "iso_639_1": "en"},
        {"file_path": "/b.jpg", "iso_639_1": None},
        {"file_path": "/c.jpg", "iso_639_1": ""},
    ]
    picked = tmdb_mod.pick_primary_poster(posters, True)
    assert picked["file_path"] == "/b.jpg"  # 无文字排最前，同类保持原序
    assert tmdb_mod.pick_primary_poster(posters, False)["file_path"] == "/a.jpg"
    assert tmdb_mod.pick_primary_poster([], True) is None


# ==================== enrich 规划：plan 携带库级语言 ====================

def test_tmdb_plan_carries_library_language(db, monkeypatch):
    from backend.emby_server import enrich_worker as ew

    monkeypatch.setattr(tmdb_mod, "tmdb_client",
                        SimpleNamespace(configured=True))
    monkeypatch.setattr(tmdb_mod, "library_metadata_language_override",
                        lambda db=None, library_id=None: "ja-JP")
    monkeypatch.setattr(ew, "_alias_tmdb_id", lambda name: None)
    item = SimpleNamespace(name="某电影", production_year=2001, library_id=7,
                           tmdb_id=None, poster_path="/p.jpg",
                           primary_image_url=None)
    plan = ew._tmdb_plan_for_item(item, None, "movie", False)
    assert plan["op"] == "search"
    assert plan["lang"] == "ja-JP"


def test_run_tmdb_batch_threads_plan_lang(db, monkeypatch):
    from backend.emby_server import enrich_worker as ew

    seen = {}

    class _FakeClient:
        def batch_details(self, ids, return_transient=False):
            seen["details"] = list(ids)
            return ([{"id": 1} for _ in ids], set())

        def batch_search(self, queries, return_transient=False):
            seen["search"] = list(queries)
            return ([None for _ in queries], set())

    monkeypatch.setattr(tmdb_mod, "tmdb_client", _FakeClient())
    plans = [(0, {"op": "details", "tmdb_id": "55", "kind": "movie",
                  "why": "nfo", "lang": "ja-JP"}),
             (1, {"op": "search", "name": "X", "year": 2000, "kind": "movie",
                  "lang": "en-US", "existing_id": None})]
    ew._run_tmdb_batch(plans)
    assert ("55", "movie", "ja-JP") in seen["details"]
    assert ("X", 2000, "movie", "en-US") in seen["search"]


def test_lang_kwargs_shape():
    # 守卫（自审抓到的 bug 形态）：拼给 _tmdb_work 的关键字 dict 必须
    # 以字符串 lang 为键——曾误写成变量作键，无覆盖时短路不触发、
    # 有覆盖时直接 NameError
    from backend.emby_server import enrich_worker as ew

    assert ew._lang_kwargs("ja-JP") == {"lang": "ja-JP"}
    assert ew._lang_kwargs(None) == {}
    assert ew._lang_kwargs("") == {}


# ==================== 迁移清单与管理端 API ====================

def test_auto_migrate_declares_library_language_columns():
    # _auto_migrate 的补列清单是函数内局部变量，照本仓既有先例读源码断言：
    # 三列必须以 (列名, 类型, 默认) 形态登记在案，漏登记 = 老库升级后
    # 查询直接报 no such column
    import pathlib

    src = (pathlib.Path(__file__).resolve().parent.parent
           / "backend" / "database.py").read_text(encoding="utf-8")
    assert '("metadata_language", "VARCHAR(16)", "NULL")' in src
    assert '("poster_language", "VARCHAR(16)", "NULL")' in src
    assert '("poster_textless_first", "BOOLEAN", "0")' in src


@pytest.fixture()
def client(db):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from backend.emby_server import portal

    staff = models.WebUser(username="boss", password_hash="x", is_staff=True)
    db.add(staff)
    db.commit()

    app = FastAPI()
    app.include_router(portal.admin_emby_router)
    app.dependency_overrides[portal.require_staff] = lambda: staff

    def _get_db():
        yield db

    app.dependency_overrides[portal.get_db] = _get_db
    with TestClient(app) as c:
        yield c, db


def test_library_api_language_fields_roundtrip(client):
    c, db = client
    resp = c.post("/api/admin/emby/libraries", json={
        "name": "日语库", "paths": ["/tmp"], "metadata_language": "ja-JP",
        "poster_language": "zh-CN", "poster_textless_first": True,
    })
    assert resp.status_code == 200, resp.text
    body = c.get("/api/admin/emby/libraries").json()
    entry = [x for x in body["libraries"] if x["name"] == "日语库"][0]
    assert entry["metadata_language"] == "ja-JP"
    assert entry["poster_language"] == "zh-CN"
    assert entry["poster_textless_first"] is True

    lib_id = entry["id"]
    # 显式传 null 清空回 NULL（＝跟随全局）
    resp = c.put(f"/api/admin/emby/libraries/{lib_id}",
                 json={"metadata_language": None})
    assert resp.status_code == 200, resp.text
    db.expire_all()
    row = db.query(em.Library).filter(em.Library.id == lib_id).one()
    assert row.metadata_language is None
    assert row.poster_language == "zh-CN"  # 未传字段不动


def test_library_api_rejects_invalid_language(client):
    c, _db = client
    resp = c.post("/api/admin/emby/libraries", json={
        "name": "坏库", "paths": ["/tmp"], "metadata_language": "xx-YY",
    })
    assert resp.status_code == 400
    resp = c.post("/api/admin/emby/libraries", json={
        "name": "坏库2", "paths": ["/tmp"], "poster_language": "fr-FR",
    })
    assert resp.status_code == 400
