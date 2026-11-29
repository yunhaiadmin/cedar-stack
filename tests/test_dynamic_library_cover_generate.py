# -*- coding: utf-8 -*-
"""动态库封面生成产品化：管理端「生成封面」对 kind='dynamic' 的库可用。

背景：render/preview 端点走 pick_recent_posters，按 MediaItem.library_id
选图；动态库成员不在任何静态库名下（成员只在 emby_dynamic_library_items
快照里），静态选图恒为空 → render_cover_bytes 返回 None → 端点 422。
本单改走成员快照：当前代 + rank 序取成员海报，其余与普通库同口径拼
collage（复用 render_collage_bytes），落盘走同一条 _write_generated_cover
（cover_source='generated'）。

内存 SQLite + 直接调函数/端点函数，不打真网络、不连生产库。
"""
import io
import json
import os
import uuid
from datetime import datetime, timezone

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import pytest
from fastapi import HTTPException
from PIL import Image
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend import models  # noqa: F401  注册全部表
from backend.database import Base
from backend.emby_server import library_cover_render as render_mod
from backend.emby_server import models as em
from backend.integrations import store


@pytest.fixture()
def db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/dyncover.db")
    Base.metadata.create_all(engine)
    em.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    store.invalidate()
    yield session
    store.invalidate()
    session.close()
    engine.dispose()


@pytest.fixture()
def posters(tmp_path):
    paths = []
    for i, color in enumerate([(20, 120, 90), (150, 60, 40),
                               (40, 60, 150), (120, 120, 30),
                               (200, 30, 90)]):
        p = tmp_path / f"poster_{i}.jpg"
        Image.new("RGB", (500, 750), color).save(str(p), "JPEG")
        paths.append(str(p))
    return paths


@pytest.fixture()
def backdrop(tmp_path):
    p = tmp_path / "backdrop.jpg"
    Image.new("RGB", (1280, 720), (90, 30, 30)).save(str(p), "JPEG")
    return str(p)


def _lib(db, name, **kw):
    kw.setdefault("collection_type", "movies")
    kw.setdefault("is_enabled", True)
    row = em.Library(guid=uuid.uuid4().hex, name=name, **kw)
    db.add(row)
    db.flush()
    return row


def _item(db, lib, name, **kw):
    kw.setdefault("last_scraped_at", datetime.now(timezone.utc))
    row = em.MediaItem(
        guid=uuid.uuid4().hex, name=name, sort_name=name,
        library_id=lib.id, has_identity=True, **kw)
    db.add(row)
    db.flush()
    return row


def _dyn_lib(db, name="动态库"):
    lib = _lib(db, name, kind="dynamic", collection_type="mixed", paths="",
               dynamic_rule=json.dumps(
                   {"content_types": ["movie"], "sort": "rating",
                    "limit": 50, "refresh": {"mode": "manual"}},
                   ensure_ascii=False))
    db.commit()
    return lib


def _member(db, lib, item, rank, generation=1, source="local"):
    row = em.DynamicLibraryItem(
        library_id=lib.id, item_id=item.id, rank=rank,
        source=source, generation=generation)
    db.add(row)
    db.flush()
    return row


def _seed_members(db, posters, ranks_posters, generation=1):
    """原库 + 若干条目 + 按 ranks_posters={rank: poster_path|None} 建成员。

    返回 (origin_lib, dyn_lib, {rank: item})。成员条目全在原库名下，
    且 last_scraped_at 已置——静态选图按 library_id 查动态库时恒为空，
    正是旧 422 的成因。
    """
    origin = _lib(db, "电影库")
    dyn_lib = _dyn_lib(db)
    items = {}
    for rank, poster in sorted(ranks_posters.items()):
        item = _item(db, origin, f"片{rank}",
                     item_type="movie", poster_path=poster)
        _member(db, dyn_lib, item, rank, generation=generation)
        items[rank] = item
    db.commit()
    return origin, dyn_lib, items


# ==================== 成员快照选图 ====================

def test_pick_dynamic_posters_rank_order_skips_posterless(db, posters):
    _origin, dyn_lib, _items = _seed_members(
        db, posters, {0: posters[0], 1: None, 2: posters[2],
                      3: posters[3], 4: posters[4]})
    picked = render_mod.pick_dynamic_library_posters(db, dyn_lib, 3)
    # rank 序、无海报的 rank 1 跳过、只取 limit 张
    assert picked == [posters[0], posters[2], posters[3]]


def test_pick_dynamic_posters_only_current_generation(db, posters):
    _origin, dyn_lib, _items = _seed_members(
        db, posters, {0: posters[0], 1: posters[1]}, generation=1)
    # 同一动态库换代：新一代成员用另外两张海报
    origin2 = _lib(db, "电影库2")
    m2a = _item(db, origin2, "新片A", item_type="movie",
                poster_path=posters[2])
    m2b = _item(db, origin2, "新片B", item_type="movie",
                poster_path=posters[3])
    _member(db, dyn_lib, m2a, 0, generation=2)
    _member(db, dyn_lib, m2b, 1, generation=2)
    db.commit()
    picked = render_mod.pick_dynamic_library_posters(db, dyn_lib, 3)
    # 只取当前代（gen 2），旧代海报 posters[0]/posters[1] 不出现
    assert picked == [posters[2], posters[3]]


def test_pick_dynamic_posters_empty_without_members(db):
    dyn_lib = _dyn_lib(db)
    assert render_mod.pick_dynamic_library_posters(db, dyn_lib, 3) == []
    assert render_mod.pick_dynamic_library_backdrop(db, dyn_lib) is None


def test_pick_dynamic_backdrop_rank_order(db, posters, backdrop):
    origin = _lib(db, "电影库")
    dyn_lib = _dyn_lib(db)
    m0 = _item(db, origin, "片0", item_type="movie",
               poster_path=posters[0])
    m1 = _item(db, origin, "片1", item_type="movie",
               poster_path=posters[1], backdrop_path=backdrop)
    _member(db, dyn_lib, m0, 0)
    _member(db, dyn_lib, m1, 1)
    db.commit()
    # rank 0 无横图，取 rank 1 的横图
    assert render_mod.pick_dynamic_library_backdrop(db, dyn_lib) == backdrop


# ==================== 渲染（复用 render_collage_bytes） ====================

def test_render_dynamic_library_produces_webp(db, posters):
    _origin, dyn_lib, _items = _seed_members(
        db, posters, {0: posters[0], 1: posters[1], 2: posters[2]})
    # 旧 422 的成因：静态选图按 library_id 查动态库，恒为空
    assert render_mod.pick_recent_posters(db, dyn_lib, 3) == []
    data = render_mod.render_cover_bytes(
        db, dyn_lib, template="poster",
        title="{library}", subtitle="{type} · {year}")
    assert data, "动态库应能渲染出封面"
    assert data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    assert Image.open(io.BytesIO(data)).size == (1920, 1080)


def test_render_dynamic_library_fewer_than_three_uses_what_exists(db, posters):
    _origin, dyn_lib, _items = _seed_members(db, posters, {0: posters[0]})
    data = render_mod.render_cover_bytes(db, dyn_lib, template="visual")
    assert data and data[:4] == b"RIFF"


def test_render_dynamic_library_no_posters_returns_none(db, posters):
    _origin, dyn_lib, _items = _seed_members(
        db, posters, {0: None, 1: None})
    assert render_mod.render_cover_bytes(
        db, dyn_lib, template="poster") is None


# ==================== 管理端端点：render / preview ====================

def test_render_endpoint_dynamic_library_succeeds_and_marks_generated(
        db, posters, tmp_path, monkeypatch):
    monkeypatch.setenv("EMBY_IMAGE_DIR", str(tmp_path))
    from backend.api import library_cover as lc
    from backend.emby_server import image_store

    _origin, dyn_lib, _items = _seed_members(
        db, posters, {0: posters[0], 1: posters[1], 2: posters[2]})
    resp = lc.render_library_cover(
        dyn_lib.id, {"template": "poster", "title": "{library}",
                     "subtitle": ""}, db=db)
    assert resp["success"] is True
    db.refresh(dyn_lib)
    assert dyn_lib.cover_source == "generated"
    assert dyn_lib.cover_path and dyn_lib.cover_path.startswith(
        "library-covers/")
    with open(os.path.join(image_store.image_dir(),
                           dyn_lib.cover_path), "rb") as fh:
        assert fh.read(4) == b"RIFF"


def test_preview_endpoint_dynamic_library_returns_webp(db, posters):
    from backend.api import library_cover as lc

    _origin, dyn_lib, _items = _seed_members(
        db, posters, {0: posters[0], 1: posters[1]})
    resp = lc.preview_library_cover(
        dyn_lib.id, {"template": "filmstrip", "title": "x",
                     "subtitle": ""}, db=db)
    assert resp.body[:4] == b"RIFF" and resp.body[8:12] == b"WEBP"


def test_render_endpoint_dynamic_library_no_posters_422(db, posters):
    from backend.api import library_cover as lc

    _origin, dyn_lib, _items = _seed_members(
        db, posters, {0: None, 1: None})
    with pytest.raises(HTTPException) as exc:
        lc.render_library_cover(
            dyn_lib.id, {"template": "poster", "title": "",
                         "subtitle": ""}, db=db)
    assert exc.value.status_code == 422
