# -*- coding: utf-8 -*-
"""路径显示名的管理端往返 + 入库播报接线（2026-11-29 路径映射小单）。

- 建库时 path_entries 带 display_name → 落 library_sources.display_name，
  且 GET /libraries 的 path_entries 原样回显（管理端编辑框靠它）；
- 改库时能改、能清空；只改 paths（老写法）时显示名保全不丢；
- 入库播报 _do_notify 发送前确实过了换名（库名里带内部路径时）。
"""
import os
from datetime import datetime, timedelta

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend import models as base_models
from backend.emby_server import models as em
from backend.emby_server import portal
from backend.integrations import store


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    base_models.Base.metadata.create_all(engine)
    em.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    store.invalidate()
    yield session
    store.invalidate()
    session.close()


@pytest.fixture()
def client(db, tmp_path):
    staff = base_models.WebUser(username="boss", password_hash="x", is_staff=True)
    db.add(staff)
    root = tmp_path / "挂载根"
    (root / "剧集" / "国产剧").mkdir(parents=True)
    mount = em.StorageMount(name="本机媒体盘", mount_type="local", path=str(root),
                            config="{}", is_enabled=True)
    db.add(mount)
    db.commit()
    db.refresh(mount)

    app = FastAPI()
    app.include_router(portal.admin_emby_router)
    app.dependency_overrides[portal.require_staff] = lambda: staff

    def _get_db():
        yield db

    app.dependency_overrides[portal.get_db] = _get_db
    with TestClient(app) as c:
        yield c, db, mount


def _entry(mount, name):
    return {"path": "/剧集/国产剧", "backend": "local",
            "mount_id": mount.id, "display_name": name}


def _source(db, library_id):
    return db.query(em.LibrarySource).filter(
        em.LibrarySource.library_id == library_id).one()


def test_create_library_stores_display_name_and_echoes_it(client):
    c, db, mount = client
    res = c.post("/api/admin/emby/libraries", json={
        "name": "国产剧",
        "collection_type": "tvshows",
        "path_entries": [_entry(mount, "MP国产剧")],
    })
    assert res.status_code == 200, res.text
    lib_id = res.json()["id"]
    assert _source(db, lib_id).display_name == "MP国产剧"
    entry = c.get("/api/admin/emby/libraries").json()["libraries"][0]["path_entries"][0]
    assert entry["display_name"] == "MP国产剧"


def test_update_library_changes_and_clears_display_name(client):
    c, db, mount = client
    res = c.post("/api/admin/emby/libraries", json={
        "name": "国产剧",
        "collection_type": "tvshows",
        "path_entries": [_entry(mount, "旧名")],
    })
    lib_id = res.json()["id"]
    res = c.put(f"/api/admin/emby/libraries/{lib_id}", json={
        "path_entries": [_entry(mount, "新名")],
    })
    assert res.status_code == 200, res.text
    db.expire_all()
    assert _source(db, lib_id).display_name == "新名"
    res = c.put(f"/api/admin/emby/libraries/{lib_id}", json={
        "path_entries": [_entry(mount, "")],
    })
    assert res.status_code == 200, res.text
    db.expire_all()
    assert _source(db, lib_id).display_name == ""


def test_update_paths_only_preserves_display_name(client):
    c, db, mount = client
    res = c.post("/api/admin/emby/libraries", json={
        "name": "国产剧",
        "collection_type": "tvshows",
        "path_entries": [_entry(mount, "保住我")],
    })
    lib_id = res.json()["id"]
    res = c.put(f"/api/admin/emby/libraries/{lib_id}", json={
        "paths": [f"mount://{mount.id}/剧集/国产剧"],
    })
    assert res.status_code == 200, res.text
    db.expire_all()
    assert _source(db, lib_id).display_name == "保住我"


def test_new_media_notify_applies_alias_before_send(db, monkeypatch):
    from backend.emby_server import new_media_notify as nmn

    db.add(base_models.WebUser(username="boss", password_hash="x", is_staff=True))
    db.add(base_models.SystemConfig(key=nmn.CONFIG_ENABLED, value="1"))
    mount = em.StorageMount(name="paul盘", mount_type="115", path="",
                            config="{}", is_enabled=True)
    db.add(mount)
    db.flush()
    lib = em.Library(guid="g9", name="国产剧", collection_type="tvshows",
                     paths=f"mount://{mount.id}/剧集/国产剧")
    db.add(lib)
    db.flush()
    db.add(em.LibrarySource(library_id=lib.id, mount_id=mount.id,
                            sub_path="/剧集/国产剧", display_name="MP国产剧"))
    db.add(em.MediaItem(guid="item-g1", library_id=lib.id, name="新片甲", item_type="movie",
                        file_path=f"mount://{mount.id}/剧集/国产剧/新片甲.mkv"))
    db.commit()
    store.invalidate()

    captured = {}

    async def _fake_send(ids, text, photos, channels):
        captured["text"] = text

    monkeypatch.setattr(nmn, "_send_to_staff", _fake_send)
    monkeypatch.setattr(nmn, "SessionLocal", lambda: db)
    nmn._do_notify(lib.id, f"mount://{mount.id}/剧集/国产剧",
                   datetime.now() - timedelta(hours=1))
    assert "MP国产剧" in captured["text"]
    assert "mount://" not in captured["text"]
