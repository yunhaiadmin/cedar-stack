"""定向扫描写回 scan_stats 时合并来源统计，不再把没走的来源误报成「为空」

背景：定向扫描（targeted_scan，Drive Changes 增量）只走命中前缀的来源，
其余来源在本轮 stats 里是 files=0 / walk_ms=0 的零条目。旧行为把整份
scan_stats 用本轮结果覆盖，没走的来源上次全量扫到的文件数被冲成 0，
管理端卡片按「files=0 = 为空」计数，于是出现「来源 7 · 6 条为空」的
误报（2026-11-29 动漫/国产剧实证：实际条条有货）。

本文件钉住：
1. 定向扫描：本轮没走的来源（files=0 且 walk_ms=0、无错误）保留上一份
   scan_stats 里的统计；本轮走过的来源用本轮新值；
2. 定向扫描：本轮真走过且真为空（walk_ms>0、files=0）的不被旧值覆盖；
3. 定向扫描：本轮来源真失败（unavailable / 带 error）的以本轮为准；
4. 全量（非定向）扫描：行为不变，整份覆盖，零条目就是零条目；
5. 没有上一份统计时定向扫描不炸，来源原样落库。
"""
import os

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend import models
from backend.emby_server import models as em
from backend.emby_server import scanner
from backend.integrations import store


LABEL_A = "mount://1/MoviePilot/剧集/动漫"
LABEL_B = "mount://2/video/剧集/动漫剧"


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


def _library(db, name, old_sources=None):
    lib = em.Library(guid=f"g-{name}", name=name, collection_type="tvshows")
    if old_sources is not None:
        lib.scan_stats = scanner.encode_scan_stats({
            "added": 10, "updated": 4, "sources": old_sources,
        })
        lib.scan_status = scanner.SCAN_STATUS_SUCCESS
    db.add(lib)
    db.commit()
    db.refresh(lib)
    return lib


def _old_sources():
    return [
        {"label": LABEL_A, "files": 38270, "added": 10, "updated": 4,
         "probed": 0, "scraped": 0, "repaired": 0, "unchanged": 38256,
         "list_calls": 55, "walk_ms": 961},
        {"label": LABEL_B, "files": 34348, "added": 0, "updated": 0,
         "probed": 0, "scraped": 0, "repaired": 0, "unchanged": 34348,
         "list_calls": 40, "walk_ms": 802},
    ]


def _sources_by_label(lib):
    stats = scanner.decode_scan_stats(lib.scan_stats)
    return {s["label"]: s for s in stats.get("sources") or []}


def test_targeted_scan_keeps_unwalked_source_stats(db):
    """定向扫描只走了 A：B 的旧统计（文件数/walk）保留，不被清零"""
    lib = _library(db, "定向合并", old_sources=_old_sources())
    scanner.finish_scan(db, lib, {
        "added": 1, "updated": 0,
        "removal_skipped": True,
        "targeted_scan": True,
        "sources": [
            {"label": LABEL_A, "files": 38271, "added": 1, "updated": 0,
             "probed": 0, "scraped": 0, "repaired": 0, "unchanged": 38270,
             "list_calls": 3, "walk_ms": 120},
            # 没走的来源在本轮是零条目
            {"label": LABEL_B, "files": 0, "added": 0, "updated": 0,
             "probed": 0, "scraped": 0, "repaired": 0, "unchanged": 0,
             "list_calls": 0, "walk_ms": 0},
        ],
    }, None)
    db.refresh(lib)
    by_label = _sources_by_label(lib)
    # 走过的用新值
    assert by_label[LABEL_A]["files"] == 38271
    assert by_label[LABEL_A]["walk_ms"] == 120
    # 没走的保留旧值，不再是 0
    assert by_label[LABEL_B]["files"] == 34348
    assert by_label[LABEL_B]["walk_ms"] == 802


def test_targeted_scan_walked_but_empty_not_restored(db):
    """定向扫描真走过 B 且真为空（walk_ms>0、files=0）：以本轮为准，不还原旧值"""
    lib = _library(db, "定向真空", old_sources=_old_sources())
    scanner.finish_scan(db, lib, {
        "added": 0, "updated": 0,
        "removal_skipped": True,
        "targeted_scan": True,
        "sources": [
            {"label": LABEL_A, "files": 38270, "added": 0, "updated": 0,
             "probed": 0, "scraped": 0, "repaired": 0, "unchanged": 38270,
             "list_calls": 55, "walk_ms": 900},
            {"label": LABEL_B, "files": 0, "added": 0, "updated": 0,
             "probed": 0, "scraped": 0, "repaired": 0, "unchanged": 0,
             "list_calls": 12, "walk_ms": 350},
        ],
    }, None)
    db.refresh(lib)
    by_label = _sources_by_label(lib)
    assert by_label[LABEL_B]["files"] == 0
    assert by_label[LABEL_B]["walk_ms"] == 350


def test_targeted_scan_failed_source_not_restored(db):
    """定向扫描里 B 本轮读不到（unavailable）：以本轮失败为准，不还原旧值"""
    lib = _library(db, "定向失败", old_sources=_old_sources())
    scanner.finish_scan(db, lib, {
        "added": 1, "updated": 0,
        "removal_skipped": True,
        "targeted_scan": True,
        "failed_roots": [f"{LABEL_B}: 挂载不可读"],
        "sources": [
            {"label": LABEL_A, "files": 38271, "added": 1, "updated": 0,
             "probed": 0, "scraped": 0, "repaired": 0, "unchanged": 38270,
             "list_calls": 3, "walk_ms": 120},
            {"label": LABEL_B, "kind": "unavailable", "error": "挂载不可读",
             "files": 0, "added": 0, "updated": 0, "probed": 0,
             "scraped": 0, "repaired": 0, "unchanged": 0},
        ],
    }, None)
    db.refresh(lib)
    by_label = _sources_by_label(lib)
    assert by_label[LABEL_B].get("kind") == "unavailable"
    assert by_label[LABEL_B]["files"] == 0


def test_full_scan_still_overwrites_sources(db):
    """全量扫描行为不变：整份覆盖，B 的零条目就是零条目，不做合并"""
    lib = _library(db, "全量覆盖", old_sources=_old_sources())
    scanner.finish_scan(db, lib, {
        "added": 0, "updated": 0,
        "sources": [
            {"label": LABEL_A, "files": 38270, "added": 0, "updated": 0,
             "probed": 0, "scraped": 0, "repaired": 0, "unchanged": 38270,
             "list_calls": 55, "walk_ms": 900},
            {"label": LABEL_B, "files": 0, "added": 0, "updated": 0,
             "probed": 0, "scraped": 0, "repaired": 0, "unchanged": 0,
             "list_calls": 0, "walk_ms": 0},
        ],
    }, None)
    db.refresh(lib)
    by_label = _sources_by_label(lib)
    assert by_label[LABEL_B]["files"] == 0
    assert by_label[LABEL_B]["walk_ms"] == 0


def test_targeted_scan_without_previous_stats(db):
    """从没扫过全量（无旧统计）时定向扫描：来源原样落库，不炸"""
    lib = _library(db, "定向无旧账")
    scanner.finish_scan(db, lib, {
        "added": 2, "updated": 0,
        "removal_skipped": True,
        "targeted_scan": True,
        "sources": [
            {"label": LABEL_A, "files": 2, "added": 2, "updated": 0,
             "probed": 0, "scraped": 0, "repaired": 0, "unchanged": 0,
             "list_calls": 1, "walk_ms": 30},
            {"label": LABEL_B, "files": 0, "added": 0, "updated": 0,
             "probed": 0, "scraped": 0, "repaired": 0, "unchanged": 0,
             "list_calls": 0, "walk_ms": 0},
        ],
    }, None)
    db.refresh(lib)
    by_label = _sources_by_label(lib)
    assert by_label[LABEL_A]["files"] == 2
    assert by_label[LABEL_B]["files"] == 0
