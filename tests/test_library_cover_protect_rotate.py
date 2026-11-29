"""封面来源保护 + 每日定时换组（NovaEmby 借鉴·封面线两项）

钉住的口径（与 NovaEmby「手动上传不被批量生成覆盖」对齐）：

- 封面分来源：``generated``（自动生成）/ ``upload``（管理员直传），
  写路径落库标记（``Library.cover_source``）；历史行没标记时按现状
  现推——有样式 = generated、无样式且有图 = upload、无图 = None。
  有样式的历史行只能按 generated 推：升级前它本来就会被自动重拼
  覆盖，推断保持旧行为；管理员重新上传一次即落标记、受保护。
- 一切**自动**路径无条件跳过手传封面：新片入库重拼（扫描钩子 +
  异步队列 worker 双闸）、每日定时换组。跳过 = 不动文件字节、
  不动 cover_path、不记失败状态、不弹任何提示。
- 管理员**手动**路径（「生成并保存」/「按最新海报重新生成」共用的
  regenerate helper）仍可换掉手传图，换完来源翻成 generated。
- 刷新档位三档：``off`` / ``on_new``（新片入库时）/ ``daily``
  （每日定时换组）；历史行按 ``cover_auto_regen`` 现推（开 = on_new）。
- 每日换组只对 daily 档 + 生成来源 + 已选样式的库排队（只入队不
  渲染，渲染仍走既有队列）；一天只跑一轮（日期标记落 system_configs，
  进程重启不重复跑）；未到点（默认 5 点前）不跑。

不碰网络、不碰生产库：渲染与队列按既有测试的打桩方式处理。
"""
import io
import os
import time
from datetime import datetime

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import pytest
from PIL import Image
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend import models
from backend.emby_server import library_covers, models as em
from backend.emby_server import portal, scanner
from backend.integrations import store


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    models.Base.metadata.create_all(engine)
    em.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    store.invalidate()
    yield session
    store.invalidate()
    session.close()


def _library(db, **kw):
    name = kw.pop("name", "电影库")
    lib = em.Library(guid=f"g-{name}", name=name, collection_type="movies", **kw)
    db.add(lib)
    db.commit()
    db.refresh(lib)
    return lib


# ==================== 来源推断（历史行没标记时） ====================

def test_source_columns_default_to_unmarked(db):
    lib = _library(db)
    assert lib.cover_source is None
    assert lib.cover_refresh_mode is None
    assert library_covers.cover_source_of(lib) is None
    assert library_covers.cover_refresh_mode_of(lib) == "off"


def test_legacy_row_with_template_derives_generated(db):
    lib = _library(db, cover_template="poster",
                   cover_path="library-covers/x.webp")
    assert library_covers.cover_source_of(lib) == "generated"
    assert library_covers.has_manual_cover(lib) is False


def test_legacy_row_without_template_derives_upload(db):
    lib = _library(db, cover_path="library-covers/x.jpg")
    assert library_covers.cover_source_of(lib) == "upload"
    assert library_covers.has_manual_cover(lib) is True


def test_explicit_marker_wins_over_derivation(db):
    """有样式也可能是手传（先配样式后传图）：标记说了算"""
    lib = _library(db, cover_template="poster",
                   cover_path="library-covers/x.jpg", cover_source="upload")
    assert library_covers.cover_source_of(lib) == "upload"
    assert library_covers.has_manual_cover(lib) is True


# ==================== 写路径落标记 ====================

class _FakeUpload:
    def __init__(self, filename, content_type, data):
        self.filename = filename
        self.content_type = content_type
        self.file = io.BytesIO(data)


def _png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (800, 450), (30, 90, 160)).save(buf, "PNG")
    return buf.getvalue()


def test_upload_marks_source_upload(db, tmp_path, monkeypatch):
    monkeypatch.setenv("EMBY_IMAGE_DIR", str(tmp_path))
    lib = _library(db, cover_template="poster")
    res = portal.upload_library_cover(
        lib.id, _FakeUpload("cover.png", "image/png", _png_bytes()), None, db)
    assert res["success"] is True
    db.expire_all()
    lib = db.query(em.Library).filter_by(id=lib.id).first()
    assert lib.cover_source == "upload"
    assert library_covers.has_manual_cover(lib) is True


def test_remove_cover_clears_source(db, tmp_path, monkeypatch):
    monkeypatch.setenv("EMBY_IMAGE_DIR", str(tmp_path))
    lib = _library(db, cover_path="library-covers/x.jpg", cover_source="upload")
    out = portal.remove_library_cover(lib.id, None, db)
    assert out["success"] is True
    db.expire_all()
    lib = db.query(em.Library).filter_by(id=lib.id).first()
    assert lib.cover_path is None
    assert lib.cover_source is None


def test_generated_write_marks_source_generated(db, tmp_path, monkeypatch):
    monkeypatch.setenv("EMBY_IMAGE_DIR", str(tmp_path))
    from backend.api import library_cover as lc

    lib = _library(db, cover_path="library-covers/old.jpg", cover_source="upload")
    relative, _old = lc._write_generated_cover(lib, b"webp-bytes")
    assert relative.startswith("library-covers/")
    assert lib.cover_source == "generated"


# ==================== 自动路径一：扫描钩子 ====================

class _RecordingQueue:
    def __init__(self):
        self.calls = []

    def __call__(self, lib_id):
        self.calls.append(lib_id)
        return True


@pytest.fixture()
def cover_queue(monkeypatch):
    from backend.api import library_cover as lc

    rec = _RecordingQueue()
    monkeypatch.setattr(lc, "enqueue_cover_regeneration", rec)
    return rec


def test_scan_hook_skips_manual_cover(db, cover_queue):
    lib = _library(db, name="手传", cover_template="poster",
                   cover_auto_regen=True, cover_path="library-covers/m.jpg",
                   cover_source="upload")
    scanner.finish_scan(db, lib, {"added": 3}, None)
    assert cover_queue.calls == []


def test_scan_hook_still_fires_for_generated_cover(db, cover_queue):
    lib = _library(db, name="生成", cover_template="poster",
                   cover_auto_regen=True, cover_path="library-covers/g.webp",
                   cover_source="generated")
    scanner.finish_scan(db, lib, {"added": 3}, None)
    assert cover_queue.calls == [lib.id]


def test_scan_hook_does_not_fire_in_daily_mode(db, cover_queue):
    """daily 档只走每日换组：扫到新片也不当场重拼"""
    lib = _library(db, name="每日", cover_template="poster",
                   cover_refresh_mode="daily",
                   cover_path="library-covers/g.webp", cover_source="generated")
    scanner.finish_scan(db, lib, {"added": 3}, None)
    assert cover_queue.calls == []


# ==================== 自动路径二：异步队列 worker ====================

class _SessionProxy:
    def __init__(self, real):
        self._real = real

    def __getattr__(self, name):
        return getattr(self._real, name)

    def close(self):
        pass


@pytest.fixture()
def cover_worker(db, monkeypatch):
    from backend import database as db_mod
    from backend.api import library_cover as lc

    monkeypatch.setattr(db_mod, "SessionLocal", lambda: _SessionProxy(db))
    monkeypatch.setattr(lc, "COVER_MIN_INTERVAL_SEC", 0.0)
    lc.stop_cover_worker(timeout=2.0)
    with lc._COVER_LOCK:
        lc._COVER_PENDING.clear()
        lc._COVER_RUNNING.clear()
        lc._COVER_STATUS.clear()
    yield lc
    lc.stop_cover_worker(timeout=5.0)
    with lc._COVER_LOCK:
        lc._COVER_PENDING.clear()
        lc._COVER_RUNNING.clear()
        lc._COVER_STATUS.clear()


def _wait_state(lc, lib_id, states, timeout=10.0):
    deadline = time.time() + timeout
    seen = {}
    while time.time() < deadline:
        seen = lc.cover_status(lib_id)
        if seen.get("state") in states:
            return seen
        time.sleep(0.02)
    raise AssertionError(f"封面任务没等到状态 {states}，最后一次是 {seen}")


def test_worker_skips_manual_cover_and_keeps_bytes(db, cover_worker, monkeypatch,
                                                  tmp_path):
    """手传封面被排进队列也要跳过：渲染一次都不调，文件字节原样"""
    monkeypatch.setenv("EMBY_IMAGE_DIR", str(tmp_path))
    from backend.emby_server import image_store

    rel = "library-covers/manual.jpg"
    target = os.path.join(image_store.image_dir(), rel)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "wb") as fh:
        fh.write(b"manual-bytes")

    rendered = []
    monkeypatch.setattr(cover_worker, "regenerate_cover_for_library",
                        lambda db_, lib_: rendered.append(lib_.id))
    lib = _library(db, name="手传队列", cover_template="poster",
                   cover_path=rel, cover_source="upload")
    db.commit()

    assert cover_worker.enqueue_cover_regeneration(lib.id) is True
    _wait_state(cover_worker, lib.id, {"done"})

    assert rendered == []
    with open(target, "rb") as fh:
        assert fh.read() == b"manual-bytes"
    db.expire_all()
    db.refresh(lib)
    assert lib.cover_path == rel
    assert lib.cover_source == "upload"


def test_worker_still_regenerates_generated_cover(db, cover_worker, monkeypatch):
    rendered = []

    def render(db_, lib_):
        rendered.append(lib_.id)
        lib_.cover_path = f"library-covers/{lib_.guid}.webp"
        return lib_.cover_path

    monkeypatch.setattr(cover_worker, "regenerate_cover_for_library", render)
    lib = _library(db, name="生成队列", cover_template="poster",
                   cover_path="library-covers/old.webp", cover_source="generated")
    db.commit()

    cover_worker.enqueue_cover_regeneration(lib.id)
    _wait_state(cover_worker, lib.id, {"done"})
    assert rendered == [lib.id]


# ==================== 手动路径仍可换掉手传图 ====================

def test_manual_regenerate_replaces_upload_and_flips_source(db, monkeypatch,
                                                            tmp_path):
    monkeypatch.setenv("EMBY_IMAGE_DIR", str(tmp_path))
    from backend.api import library_cover as lc

    monkeypatch.setattr(lc, "render_cover_bytes", lambda *a, **k: b"new-webp")
    lib = _library(db, name="手动换", cover_template="poster",
                   cover_path="library-covers/manual.jpg", cover_source="upload")
    db.commit()

    _new, _old = lc.regenerate_cover_for_library(db, lib)
    db.commit()
    db.expire_all()
    db.refresh(lib)
    assert lib.cover_source == "generated"
    from backend.emby_server import image_store
    with open(os.path.join(image_store.image_dir(), lib.cover_path), "rb") as fh:
        assert fh.read() == b"new-webp"


# ==================== 刷新档位 ====================

def test_refresh_mode_derives_from_legacy_bool(db):
    on = _library(db, name="开", cover_auto_regen=True)
    off = _library(db, name="关")
    assert library_covers.cover_refresh_mode_of(on) == "on_new"
    assert library_covers.cover_refresh_mode_of(off) == "off"


def test_refresh_mode_column_wins_over_legacy_bool(db):
    lib = _library(db, name="每日档", cover_auto_regen=False,
                   cover_refresh_mode="daily")
    assert library_covers.cover_refresh_mode_of(lib) == "daily"


def test_portal_update_sets_mode_and_syncs_legacy_bool(db):
    lib = _library(db, name="改档")
    portal.update_library(
        lib.id, portal.LibraryUpdate(cover_refresh_mode="daily"), None, db)
    db.expire_all()
    lib = db.query(em.Library).filter_by(id=lib.id).first()
    assert lib.cover_refresh_mode == "daily"
    assert bool(lib.cover_auto_regen) is False  # 只有 on_new 才同步为开

    portal.update_library(
        lib.id, portal.LibraryUpdate(cover_refresh_mode="on_new"), None, db)
    db.expire_all()
    lib = db.query(em.Library).filter_by(id=lib.id).first()
    assert lib.cover_refresh_mode == "on_new"
    assert bool(lib.cover_auto_regen) is True


def test_portal_update_rejects_bad_mode(db):
    from fastapi import HTTPException

    lib = _library(db, name="坏档")
    with pytest.raises(HTTPException) as excinfo:
        portal.update_library(
            lib.id, portal.LibraryUpdate(cover_refresh_mode="weekly"), None, db)
    assert excinfo.value.status_code == 400


def test_portal_legacy_bool_write_syncs_mode(db):
    """老客户端只传 cover_auto_regen：档位列跟着同步，不留两套口径"""
    lib = _library(db, name="老口径")
    portal.update_library(
        lib.id, portal.LibraryUpdate(cover_auto_regen=True), None, db)
    db.expire_all()
    lib = db.query(em.Library).filter_by(id=lib.id).first()
    assert lib.cover_refresh_mode == "on_new"
    assert bool(lib.cover_auto_regen) is True


# ==================== 每日换组 ====================

@pytest.fixture()
def rotation_queue(monkeypatch):
    from backend.api import library_cover as lc

    rec = _RecordingQueue()
    monkeypatch.setattr(lc, "enqueue_cover_regeneration", rec)
    return rec


def _at(day_hour):
    return datetime(2026, 11, 29, day_hour, 30)


def test_daily_rotation_targets_only_daily_generated(db, rotation_queue):
    from backend.emby_server import cover_rotation

    daily_gen = _library(db, name="每日生成", cover_template="poster",
                         cover_refresh_mode="daily",
                         cover_path="library-covers/a.webp",
                         cover_source="generated")
    _library(db, name="每日手传", cover_template="poster",
             cover_refresh_mode="daily", cover_path="library-covers/b.jpg",
             cover_source="upload")
    _library(db, name="入库档", cover_template="poster",
             cover_refresh_mode="on_new", cover_path="library-covers/c.webp",
             cover_source="generated")
    _library(db, name="关着", cover_template="poster",
             cover_refresh_mode="off", cover_path="library-covers/d.webp",
             cover_source="generated")
    _library(db, name="每日没样式", cover_refresh_mode="daily",
             cover_path="library-covers/e.webp", cover_source="generated")

    ran = cover_rotation.run_daily_rotation(db, now=_at(6))
    assert rotation_queue.calls == [daily_gen.id]
    assert ran == 1

    # 同一天再跑一轮：日期标记拦住，不重复排队
    ran2 = cover_rotation.run_daily_rotation(db, now=_at(9))
    assert ran2 == 0
    assert rotation_queue.calls == [daily_gen.id]


def test_daily_rotation_not_due_before_hour(db, rotation_queue):
    from backend.emby_server import cover_rotation

    _library(db, name="每日生成", cover_template="poster",
             cover_refresh_mode="daily", cover_path="library-covers/a.webp",
             cover_source="generated")
    assert cover_rotation.rotation_due(db, _at(4)) is False
    assert cover_rotation.run_daily_rotation(db, now=_at(4)) == 0
    assert rotation_queue.calls == []
    # 没到点不写标记：到点后仍能正常跑
    assert cover_rotation.rotation_due(db, _at(6)) is True


def test_daily_rotation_legacy_daily_via_bool_is_not_daily(db, rotation_queue):
    """cover_auto_regen=True 只是 on_new 档，不会被每日换组误伤"""
    from backend.emby_server import cover_rotation

    _library(db, name="老开关", cover_template="poster", cover_auto_regen=True,
             cover_path="library-covers/a.webp", cover_source="generated")
    assert cover_rotation.run_daily_rotation(db, now=_at(6)) == 0
    assert rotation_queue.calls == []


# ==================== 注册表 ====================

def test_rotation_task_registered_in_both_contexts():
    from backend import background_tasks as bt

    assert "cover_daily_rotation" in bt.task_names(bt.CONTEXT_WORKER)
    assert "cover_daily_rotation" in bt.task_names(bt.CONTEXT_MONOLITH)


# ==================== 老行补列口径 ====================

def test_old_row_null_marker_columns_read_fine(db):
    """补列后为 NULL 的老行：推断不许报错、不许默认变成手传或每日档"""
    lib = _library(db, name="老行", cover_template="poster",
                   cover_path="library-covers/x.webp", cover_auto_regen=True)
    db.execute(text(
        "UPDATE emby_libraries SET cover_source = NULL, cover_refresh_mode = NULL"))
    db.commit()
    db.expire_all()
    db.refresh(lib)
    assert library_covers.cover_source_of(lib) == "generated"
    assert library_covers.cover_refresh_mode_of(lib) == "on_new"
