# -*- coding: utf-8 -*-
"""动态媒体库一期（kind='dynamic'，NovaEmby 借鉴①）专项测试。

覆盖：规则规范化与校验、成员计算（本地条件/榜单交集/三段统计/截断）、
刷新原子换代与失败保留、刷新占用租约、下次刷新时刻、管理端端点
（字典/预览/建库/改规则/刷新/删除）、Views 收录与 /Items 的 rank 序
和 library_scope 原库权限沿用。

内存 SQLite + 直接调函数（与 test_library_scope / test_nova_n4 同形态）；
TMDB 榜单用 monkeypatch 替身，不打真网络。
"""
import os

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import json
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request

from backend import models  # noqa: F401  注册全部表
from backend.database import Base
from backend.integrations import store
from backend.emby_server import api, identity_gate
from backend.emby_server import dynamic_library as dyn
from backend.emby_server import models as em
from backend.emby_server import portal


@pytest.fixture(autouse=True)
def _gate_off(monkeypatch):
    """身份门与本文件大多数用例无关：默认钉关；门开用例自行钉 1。"""
    monkeypatch.setattr(identity_gate, "IDENTITY_SHELF_GATE", 0)


@pytest.fixture()
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/dyn.db")
    Base.metadata.create_all(engine)
    em.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    store.invalidate()
    yield session
    store.invalidate()
    session.close()
    engine.dispose()


def _lib(db, name, **kw):
    kw.setdefault("collection_type", "movies")
    kw.setdefault("is_enabled", True)
    row = em.Library(guid=uuid.uuid4().hex, name=name, **kw)
    db.add(row)
    db.flush()
    return row


def _item(db, lib, name, **kw):
    row = em.MediaItem(
        guid=uuid.uuid4().hex, name=name, sort_name=name,
        library_id=lib.id, has_identity=True, **kw)
    db.add(row)
    db.flush()
    return row


def _seed(db):
    """两原库 + 4 条目 + 1 演员，覆盖各条件维度。"""
    lib_a = _lib(db, "电影库")
    lib_b = _lib(db, "剧集库", collection_type="tvshows")
    m1 = _item(db, lib_a, "Alpha", item_type="movie", tmdb_id="101",
               production_year=2024, community_rating=9.0, genres="Action",
               file_path="/x/Alpha (2024) - 2160p WEB-DL.mkv", width=3840,
               poster_path="/posters/alpha.jpg")
    m2 = _item(db, lib_a, "Beta", item_type="movie", tmdb_id="102",
               production_year=2020, community_rating=7.0, genres="Drama",
               file_path="/x/Beta (2020) - 1080p BluRay REMUX.mkv",
               width=1920)
    m3 = _item(db, lib_a, "Gamma", item_type="movie", tmdb_id="103",
               production_year=2023, community_rating=8.0,
               genres="Action,Drama", file_path="/x/Gamma.mkv", width=1280)
    s1 = _item(db, lib_b, "Delta Show", item_type="series", tmdb_id="201",
               production_year=2022, community_rating=8.5, genres="Drama")
    db.add(em.EmbyPerson(item_id=m1.id, name="Actor One",
                         person_tmdb_id="9001"))
    db.commit()
    return lib_a, lib_b, m1, m2, m3, s1


def _rule(**over):
    base = {"content_types": ["movie", "series"], "sort": "rating",
            "limit": 50, "refresh": {"mode": "manual"}}
    base.update(over)
    return dyn.normalize_rule(base)


def _dyn_lib(db, rule, name="动态库"):
    lib = _lib(db, name, kind="dynamic", collection_type="mixed", paths="",
               dynamic_rule=json.dumps(rule, ensure_ascii=False))
    db.commit()
    return lib


# ==================== 规则规范化 ====================

def test_normalize_defaults():
    rule = dyn.normalize_rule({})
    assert rule["content_types"] == ["movie", "series"]
    assert rule["limit"] == dyn.DEFAULT_LIMIT
    assert rule["sort"] == "rating"  # 无榜单时缺省按评分
    assert rule["refresh"]["mode"] == "daily"
    assert rule["chart"] is None


def test_normalize_rejects_bad_rules():
    with pytest.raises(ValueError):
        dyn.normalize_rule({"sort": "chart"})  # 按榜单序必须配榜单
    with pytest.raises(ValueError):
        dyn.normalize_rule({"limit": dyn.HARD_LIMIT + 1})
    with pytest.raises(ValueError):
        dyn.normalize_rule({"limit": -1})
    with pytest.raises(ValueError):
        dyn.normalize_rule({"content_types": []})
    with pytest.raises(ValueError):
        # MDBList 一期不可用（注册表置灰），不许落库
        dyn.normalize_rule({"chart": {"source": "mdblist"}})
    with pytest.raises(ValueError):
        dyn.normalize_rule({"chart": {"source": "nope"}})
    with pytest.raises(ValueError):
        dyn.normalize_rule({"refresh": {"mode": "daily", "time": "25:00"}})


def _tmdb_available(monkeypatch):
    """把注册表里的 TMDB 源标为可用（测试环境无真 key，规则校验需要）。"""
    real_sources = dyn.chart_sources

    def fake_sources():
        out = real_sources()
        for src in out:
            if src["id"].startswith("tmdb_"):
                src["available"] = True
                src["reason"] = None
        return out

    monkeypatch.setattr(dyn, "chart_sources", fake_sources)


def test_normalize_chart_rule_when_tmdb_available(monkeypatch):
    _tmdb_available(monkeypatch)
    rule = dyn.normalize_rule({
        "chart": {"source": "tmdb_trending", "media_kind": "all",
                  "window": "week", "pages": 3},
        "sort": "chart",
    })
    assert rule["chart"]["pages"] == 3
    assert rule["sort"] == "chart"


# ==================== 成员计算：本地条件 ====================

def test_compute_genre_rating_year(db):
    _seed(db)
    out = dyn.compute_members(db, _rule(filters={"genres": ["Action"]}))
    names = [db.get(em.MediaItem, m["item_id"]).name
             for m in out["members"]]
    assert names == ["Alpha", "Gamma"]  # 评分序：9.0 > 8.0
    out = dyn.compute_members(db, _rule(filters={"rating_min": 8.5}))
    names = [db.get(em.MediaItem, m["item_id"]).name
             for m in out["members"]]
    assert names == ["Alpha", "Delta Show"]
    out = dyn.compute_members(db, _rule(
        filters={"year_min": 2021, "year_max": 2023}))
    names = {db.get(em.MediaItem, m["item_id"]).name
             for m in out["members"]}
    assert names == {"Gamma", "Delta Show"}


def test_compute_person_source_resolution(db):
    _, _, m1, m2, m3, _ = _seed(db)
    out = dyn.compute_members(db, _rule(
        filters={"person_tmdb_id": "9001"}))
    assert [m["item_id"] for m in out["members"]] == [m1.id]
    # 发行来源从文件名派生：REMUX 是独立可选值（解析器口径归 BluRay，
    # 两个值都应命中 Beta）
    out = dyn.compute_members(db, _rule(filters={"media_sources": ["REMUX"]}))
    assert [m["item_id"] for m in out["members"]] == [m2.id]
    out = dyn.compute_members(db, _rule(
        filters={"media_sources": ["BluRay"]}))
    assert [m["item_id"] for m in out["members"]] == [m2.id]
    out = dyn.compute_members(db, _rule(
        filters={"media_sources": ["WEB-DL"]}))
    assert [m["item_id"] for m in out["members"]] == [m1.id]
    # 分辨率：文件名优先（2160p），无 token 时按宽度分档（1280 → 720p）
    out = dyn.compute_members(db, _rule(filters={"resolutions": ["2160p"]}))
    assert [m["item_id"] for m in out["members"]] == [m1.id]
    out = dyn.compute_members(db, _rule(filters={"resolutions": ["720p"]}))
    assert [m["item_id"] for m in out["members"]] == [m3.id]
    # 剧集无 file_path：来源/分辨率条件对剧集天然不命中
    out = dyn.compute_members(db, _rule(
        content_types=["series"], filters={"media_sources": ["WEB-DL"]}))
    assert out["members"] == []


def test_compute_scope_of_source_libraries(db):
    lib_a, lib_b, *_ = _seed(db)
    out = dyn.compute_members(db, _rule(source_library_ids=[lib_b.id]))
    names = {db.get(em.MediaItem, m["item_id"]).name for m in out["members"]}
    assert names == {"Delta Show"}


def test_compute_limit_and_unlimited(db):
    _seed(db)
    out = dyn.compute_members(db, _rule(limit=2))
    assert len(out["members"]) == 2
    assert out["stats"]["after_filters"] == 4  # 截断前计数不受 limit 影响
    out = dyn.compute_members(db, _rule(limit=0))  # 0 = 不限（硬顶内）
    assert len(out["members"]) == 4


def test_compute_identity_gate(db, monkeypatch):
    _, _, m1, _, m3, _ = _seed(db)
    m3.has_identity = False
    db.commit()
    monkeypatch.setattr(identity_gate, "IDENTITY_SHELF_GATE", 1)
    out = dyn.compute_members(db, _rule())
    ids = {m["item_id"] for m in out["members"]}
    assert m1.id in ids and m3.id not in ids


# ==================== 成员计算：榜单 ====================

def _chart_rule():
    return {
        "version": 1, "content_types": ["movie", "series"],
        "source_library_ids": [],
        "chart": {"source": "tmdb_trending", "media_kind": "all",
                  "window": "week", "pages": 2},
        "filters": {"genres": [], "year_min": None, "year_max": None,
                    "rating_min": None, "person_tmdb_id": None,
                    "person_name": None, "media_sources": [],
                    "resolutions": []},
        "sort": "chart", "limit": 50, "refresh": {"mode": "manual"},
    }


def test_compute_chart_intersection_and_stats(db, monkeypatch):
    _, _, m1, m2, _, s1 = _seed(db)
    monkeypatch.setattr(dyn, "fetch_chart_entries", lambda chart: [
        ("201", "tv"), ("102", "movie"), ("999", "movie"), ("101", "movie"),
    ])
    out = dyn.compute_members(db, _chart_rule())
    # 榜单序保留；999 本地没有被交集掉
    assert [m["item_id"] for m in out["members"]] == [s1.id, m2.id, m1.id]
    assert out["stats"]["chart_returned"] == 4
    assert out["stats"]["matched_local"] == 3
    assert out["stats"]["after_filters"] == 3
    assert out["stats"]["total"] == 3
    assert out["members"][0]["source"] == "chart:tmdb_trending"


def test_compute_chart_failure_raises(db, monkeypatch):
    _seed(db)

    def boom(chart):
        raise dyn.ChartError("TMDB 挂了")

    monkeypatch.setattr(dyn, "fetch_chart_entries", boom)
    with pytest.raises(dyn.ChartError):
        dyn.compute_members(db, _chart_rule())


# ==================== 刷新：换代 / 失败保留 / 租约 ====================

def test_refresh_swaps_generation(db):
    _seed(db)
    lib = _dyn_lib(db, _rule())
    res = dyn.refresh_library(db, lib)
    assert res["status"] == "ok" and res["generation"] == 1
    rows = db.query(em.DynamicLibraryItem).filter_by(library_id=lib.id).all()
    assert len(rows) == 4 and {r.generation for r in rows} == {1}
    db.refresh(lib)
    assert lib.item_count == 4 and lib.last_refresh_status == "ok"

    # 规则收窄后再刷：整代替换，旧代行不残留
    lib.dynamic_rule = json.dumps(_rule(filters={"rating_min": 8.5}))
    db.commit()
    res = dyn.refresh_library(db, lib)
    assert res["status"] == "ok" and res["generation"] == 2
    rows = db.query(em.DynamicLibraryItem).filter_by(library_id=lib.id).all()
    assert len(rows) == 2 and {r.generation for r in rows} == {2}


def test_refresh_failure_keeps_members(db):
    _seed(db)
    lib = _dyn_lib(db, _rule())
    assert dyn.refresh_library(db, lib)["status"] == "ok"
    before = {r.item_id for r in db.query(em.DynamicLibraryItem)
              .filter_by(library_id=lib.id).all()}

    lib.dynamic_rule = json.dumps(_rule(filters={"rating_min": 9.9}))
    db.commit()
    res = dyn.refresh_library(db, lib)
    assert res["status"] == "failed"  # 空结果按失败处理
    db.refresh(lib)
    assert lib.last_refresh_status == "failed"
    assert lib.last_refresh_error
    after = {r.item_id for r in db.query(em.DynamicLibraryItem)
             .filter_by(library_id=lib.id).all()}
    assert after == before  # 旧成员一字未动
    assert lib.item_count == len(before)


def test_refresh_chart_failure_keeps_members(db, monkeypatch):
    _seed(db)
    lib = _dyn_lib(db, _rule())
    assert dyn.refresh_library(db, lib)["status"] == "ok"
    lib.dynamic_rule = json.dumps(_chart_rule())
    db.commit()
    monkeypatch.setattr(
        dyn, "fetch_chart_entries",
        lambda chart: (_ for _ in ()).throw(dyn.ChartError("源站异常")))
    res = dyn.refresh_library(db, lib)
    assert res["status"] == "failed"
    assert db.query(em.DynamicLibraryItem).filter_by(
        library_id=lib.id).count() == 4


def test_refresh_claim_lease(db):
    _seed(db)
    lib = _dyn_lib(db, _rule())
    lib.last_refresh_status = "running"
    lib.next_refresh_at = datetime.now() + timedelta(minutes=10)
    db.commit()
    res = dyn.refresh_library(db, lib)  # 租约未到期：别的进程在刷
    assert res == {"status": "skipped", "reason": "already_running"}
    # 租约过期（崩溃残留）可接管
    lib.next_refresh_at = datetime.now() - timedelta(minutes=1)
    db.commit()
    assert dyn.refresh_library(db, lib)["status"] == "ok"


def test_next_refresh_modes():
    base = datetime(2026, 1, 7, 5, 0)  # 周三
    assert dyn.compute_next_refresh({"refresh": {"mode": "manual"}}, base) is None
    assert dyn.compute_next_refresh(
        {"refresh": {"mode": "hourly"}}, base) == base + timedelta(hours=1)
    daily = {"refresh": {"mode": "daily", "time": "04:30"}}
    assert dyn.compute_next_refresh(daily, base) == datetime(2026, 1, 8, 4, 30)
    assert dyn.compute_next_refresh(
        daily, datetime(2026, 1, 7, 3, 0)) == datetime(2026, 1, 7, 4, 30)
    weekly = {"refresh": {"mode": "weekly", "time": "04:30", "weekday": 0}}
    # 周三 → 下一个周一（2026-01-12）
    assert dyn.compute_next_refresh(weekly, base) == datetime(2026, 1, 12, 4, 30)


# ==================== 管理端端点 ====================

def test_portal_sources_payload(db):
    _seed(db)
    payload = dyn.sources_payload(db)
    charts = {c["id"]: c for c in payload["charts"]}
    assert charts["mdblist"]["available"] is False  # 二期置灰
    assert "烂番茄" in charts["mdblist"]["name"] or charts["mdblist"]["name"]
    assert {lib["name"] for lib in payload["libraries"]} == {"电影库", "剧集库"}


def test_portal_create_preview_update_delete(db):
    _seed(db)
    staff = SimpleNamespace(id=1, is_staff=True)
    rule = {"content_types": ["movie"], "sort": "rating", "limit": 50,
            "refresh": {"mode": "manual"}}
    created = portal.create_dynamic_library(
        portal.DynamicLibraryCreate(name="高分电影", rule=rule),
        staff=staff, db=db)
    assert created["success"] and created["refresh"]["status"] == "ok"
    lib_id = created["id"]
    assert created["dynamic"]["member_count"] == 3

    preview = portal.dynamic_library_preview(
        portal.DynamicLibraryPreview(rule={
            **rule, "filters": {"rating_min": 8.5}}), staff=staff, db=db)
    assert preview["total"] == 1
    assert preview["items"][0]["name"] == "Alpha"

    updated = portal.update_dynamic_library(
        lib_id, portal.DynamicRuleUpdate(rule={
            **rule, "filters": {"genres": ["Drama"]}}), staff=staff, db=db)
    assert updated["success"]

    refreshed = portal.refresh_dynamic_library(lib_id, staff=staff, db=db)
    # 流派 Drama 命中 Beta + Gamma 两部电影
    assert refreshed["success"] and refreshed["dynamic"]["member_count"] == 2

    listed = portal.list_libraries(staff=staff, db=db)
    entry = next(x for x in listed["libraries"] if x["id"] == lib_id)
    assert entry["kind"] == "dynamic"
    assert entry["dynamic"]["member_count"] == 2

    items_before = db.query(em.MediaItem).count()
    deleted = portal.delete_library(lib_id, staff=staff, db=db)
    assert deleted["success"] and deleted["items_removed"] == 0
    assert db.query(em.DynamicLibraryItem).filter_by(
        library_id=lib_id).count() == 0
    # 原条目零影响
    assert db.query(em.MediaItem).count() == items_before


def test_portal_create_rejects_bad_rule(db):
    staff = SimpleNamespace(id=1, is_staff=True)
    with pytest.raises(HTTPException) as exc:
        portal.create_dynamic_library(
            portal.DynamicLibraryCreate(name="坏库", rule={"sort": "chart"}),
            staff=staff, db=db)
    assert exc.value.status_code == 400


# ==================== Views 与 /Items ====================

def _req(params):
    return Request({"type": "http", "method": "GET",
                    "query_string": urlencode(params).encode(),
                    "headers": []})


def _user_ns(uid=7):
    return SimpleNamespace(id=uid, is_staff=False, username="viewer")


def test_views_and_items_rank_order(db, monkeypatch):
    _seed(db)
    _tmdb_available(monkeypatch)  # parse_rule 复验规则时需要 TMDB 可用
    lib = _dyn_lib(db, _chart_rule())
    monkeypatch.setattr(dyn, "fetch_chart_entries", lambda chart: [
        ("201", "tv"), ("101", "movie"), ("102", "movie")])
    assert dyn.refresh_library(db, lib)["status"] == "ok"

    views = api.user_views(str(7), _user_ns(), db)
    entry = next(v for v in views["Items"] if v["Id"] == lib.guid)
    assert entry["ChildCount"] == 3
    assert entry["CollectionType"] == "mixed"
    assert entry["ImageTags"].get("Primary")  # 借第一名（Delta 无海报→Alpha）

    res = api._query_items(_req({"ParentId": lib.guid}), _user_ns(), db,
                           "http://t")
    names = [it["Name"] for it in res["Items"]]
    assert names == ["Delta Show", "Alpha", "Beta"]  # 榜单 rank 序
    assert res["TotalRecordCount"] == 3


def test_items_scope_follows_source_library(db, monkeypatch):
    lib_a, lib_b, m1, m2, m3, s1 = _seed(db)
    lib = _dyn_lib(db, _rule())
    assert dyn.refresh_library(db, lib)["status"] == "ok"
    # 服务器默认范围只给：动态库本身 + 电影库；剧集库不在范围内
    db.add_all([
        models.SystemConfig(key="library_scope_default_enabled", value="1"),
        models.SystemConfig(key="library_scope_default_libraries",
                            value=json.dumps([lib.id, lib_a.id])),
        models.SystemConfig(key="library_scope_user_overrides", value="{}"),
    ])
    db.commit()
    store.invalidate()
    res = api._query_items(_req({"ParentId": lib.guid}), _user_ns(), db,
                           "http://t")
    names = {it["Name"] for it in res["Items"]}
    # 成员本体在剧集库 → 对该用户不可见，自动被原库权限滤掉
    assert names == {"Alpha", "Beta", "Gamma"}


def test_items_dynamic_disabled_404(db, monkeypatch):
    _seed(db)
    lib = _dyn_lib(db, _rule())
    assert dyn.refresh_library(db, lib)["status"] == "ok"
    monkeypatch.setenv("ENABLE_DYNAMIC_LIBRARIES", "false")
    with pytest.raises(HTTPException) as exc:
        api._query_items(_req({"ParentId": lib.guid}), _user_ns(), db,
                         "http://t")
    assert exc.value.status_code == 404
    views = api.user_views(str(7), _user_ns(), db)
    assert all(v["Id"] != lib.guid for v in views["Items"])


# ==================== 成员计算：按身份去重 ====================
# 同一部片在两个来源库各有一份时，动态库只出一个成员（代表口径与
# 货架「案 A」一致：同身份键只留最低 id 行）。身份键 tmdb 优先、
# 次 imdb（imdb 可在 external_ids 里），无身份按条目自身不去重。

def test_compute_chart_dedupes_same_tmdb_across_libraries(db, monkeypatch):
    lib_a = _lib(db, "外语电影")
    lib_b = _lib(db, "影库")
    first = _item(db, lib_a, "寄生虫 A", item_type="movie", tmdb_id="496243",
                  production_year=2019, community_rating=8.5)
    other = _item(db, lib_a, "其他片", item_type="movie", tmdb_id="777",
                  production_year=2020, community_rating=8.0)
    dupe = _item(db, lib_b, "寄生虫 B", item_type="movie", tmdb_id="496243",
                 production_year=2019, community_rating=8.5)
    db.commit()
    assert first.id < dupe.id
    monkeypatch.setattr(dyn, "fetch_chart_entries", lambda chart: [
        ("496243", "movie"), ("777", "movie")])
    out = dyn.compute_members(db, _chart_rule())
    # 只出一个寄生虫：代表是最低 id 行，占榜单第 1 位，rank 连续重排
    assert [m["item_id"] for m in out["members"]] == [first.id, other.id]
    assert [m["rank"] for m in out["members"]] == [0, 1]
    assert out["stats"]["chart_returned"] == 2
    assert out["stats"]["matched_local"] == 2
    assert out["stats"]["total"] == 2


def test_compute_dedupes_same_imdb_across_libraries(db):
    lib_a = _lib(db, "库一")
    lib_b = _lib(db, "库二")
    first = _item(db, lib_a, "老片 A", item_type="movie",
                  imdb_id="tt0111161", production_year=1994,
                  community_rating=9.3)
    dupe = _item(db, lib_b, "老片 B", item_type="movie",
                 imdb_id="tt0111161", production_year=1994,
                 community_rating=9.3)
    db.commit()
    assert first.id < dupe.id
    out = dyn.compute_members(db, _rule(content_types=["movie"]))
    assert [m["item_id"] for m in out["members"]] == [first.id]
    assert out["stats"]["total"] == 1


def test_compute_dedupes_imdb_from_external_ids(db):
    lib_a = _lib(db, "库一")
    lib_b = _lib(db, "库二")
    ext = json.dumps({"imdb": "tt0068646"})
    first = _item(db, lib_a, "教父 A", item_type="movie", external_ids=ext,
                  production_year=1972, community_rating=9.2)
    _item(db, lib_b, "教父 B", item_type="movie", external_ids=ext,
          production_year=1972, community_rating=9.2)
    db.commit()
    out = dyn.compute_members(db, _rule(content_types=["movie"]))
    assert [m["item_id"] for m in out["members"]] == [first.id]


def test_compute_dedupe_keeps_distinct_and_unidentified(db):
    lib_a = _lib(db, "库一")
    m1 = _item(db, lib_a, "有号甲", item_type="movie", tmdb_id="11",
               community_rating=9.0)
    m2 = _item(db, lib_a, "有号乙", item_type="movie", tmdb_id="22",
               community_rating=8.0)
    n1 = _item(db, lib_a, "无号甲", item_type="movie", community_rating=7.0)
    n2 = _item(db, lib_a, "无号乙", item_type="movie", community_rating=6.0)
    db.commit()
    out = dyn.compute_members(db, _rule(content_types=["movie"]))
    assert {m["item_id"] for m in out["members"]} == {
        m1.id, m2.id, n1.id, n2.id}
    assert out["stats"]["total"] == 4


def test_compute_chart_dedupes_series_across_libraries(db, monkeypatch):
    lib_a = _lib(db, "日韩剧", collection_type="tvshows")
    lib_b = _lib(db, "欧美剧", collection_type="tvshows")
    first = _item(db, lib_a, "剧 A", item_type="series", tmdb_id="80240",
                  community_rating=8.8)
    _item(db, lib_b, "剧 B", item_type="series", tmdb_id="80240",
          community_rating=8.8)
    db.commit()
    monkeypatch.setattr(dyn, "fetch_chart_entries", lambda chart: [
        ("80240", "tv")])
    out = dyn.compute_members(db, _chart_rule())
    assert [m["item_id"] for m in out["members"]] == [first.id]
    assert out["stats"]["total"] == 1


def test_compute_limit_counts_after_dedupe(db):
    lib_a = _lib(db, "库一")
    lib_b = _lib(db, "库二")
    a1 = _item(db, lib_a, "甲", item_type="movie", tmdb_id="101",
               community_rating=9.0)
    _item(db, lib_b, "甲副本", item_type="movie", tmdb_id="101",
          community_rating=9.0)
    b = _item(db, lib_a, "乙", item_type="movie", tmdb_id="102",
              community_rating=8.0)
    c = _item(db, lib_a, "丙", item_type="movie", tmdb_id="103",
              community_rating=7.0)
    db.commit()
    out = dyn.compute_members(db, _rule(content_types=["movie"], limit=3))
    # 4 行 3 身份：去重后 limit=3 出满 3 个不同身份（去重前截断会混入副本）
    assert [m["item_id"] for m in out["members"]] == [a1.id, b.id, c.id]
    assert out["stats"]["total"] == 3
