"""截图补剧照（NovaEmby 借鉴 3）：完全无图的单集后台截帧补图。

钉死（用户点选时定的死限量）：
- 只补 episode 且四图字段全空的条目；有任一图、非单集、元数据
  锁定、已合并/软删一律 skipped，截帧函数一次都不许调。
- 每集最多一帧：补成后再处理恒 skipped；截帧位置 = 时长 1/3，
  首帧近黑才许同轮内换 1/2 处再截一次，两处都近黑按失败记账。
- 失败不重试轰炸：首试失败当天不再试，隔日可重试 1 次，两次
  都败 given_up 永久放弃。
- 每晚上限：当日尝试数达 episode_still_nightly_limit 即 quota，
  不记尝试、不截帧。
- 前台活跃让路（yielded）、并发闸被占（busy）都不记尝试。
- 配置家族 episode_still 已在 config_schema/config_service 登记，
  默认值与钳制范围与 worker 读侧一致；任务已注册进
  background_tasks（仅 worker 上下文）。
- 落图只写 poster_path / primary_image_source / poster_blur_hash，
  不碰 enrich_status。
"""
from __future__ import annotations

import io
import os
import uuid
from datetime import datetime, timedelta

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import pytest  # noqa: E402
from PIL import Image  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

from backend import models as base_models  # noqa: E402
from backend.emby_server import episode_still_worker as still  # noqa: E402
from backend.emby_server import foreground_activity, media_probe  # noqa: E402
from backend.emby_server import models as em  # noqa: E402


def _jpeg(rgb) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (96, 54), rgb).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


BRIGHT = _jpeg((210, 210, 210))
DARK = _jpeg((2, 2, 2))


@pytest.fixture()
def db_factory(tmp_path, monkeypatch):
    monkeypatch.setenv("EMBY_IMAGE_DIR", str(tmp_path / "images"))
    monkeypatch.setenv("EMBY_LOCALIZE_IMAGES", "1")
    monkeypatch.setattr(still, "_ITEM_PAUSE_SEC", 0)
    monkeypatch.setattr(foreground_activity, "active", lambda *a, **k: False)
    engine = create_engine("sqlite://",
                           connect_args={"check_same_thread": False},
                           poolclass=StaticPool)
    base_models.Base.metadata.create_all(engine)
    em.Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


@pytest.fixture()
def db(db_factory):
    session = db_factory()
    yield session
    session.close()


@pytest.fixture()
def resolver(monkeypatch):
    """替身输入解析：一切条目都解析成本地假路径（不碰真挂载）。"""
    def fake(db_, item):
        return (("/fake/video.mkv", {}, 123456, "mkv"), None)
    monkeypatch.setattr(media_probe, "resolve_probe_input", fake)
    return fake


@pytest.fixture()
def grab(monkeypatch):
    """替身截帧：记录每次 seek，默认回一张亮帧。"""
    calls: list = []

    def fake(path, headers, seek, cfg):
        calls.append(seek)
        return BRIGHT

    monkeypatch.setattr(still, "_grab_frame", fake)
    return calls


def _library(db):
    lib = em.Library(guid=uuid.uuid4().hex, name="剧集库",
                     collection_type="tvshows", kind="local")
    db.add(lib)
    db.flush()
    return lib


def _episode(db, lib, name="第1集", **kw):
    kw.setdefault("item_type", "episode")
    kw.setdefault("file_path", "/mnt/media/show/e01.mkv")
    kw.setdefault("enrich_status", "done")
    item = em.MediaItem(guid=uuid.uuid4().hex, library_id=lib.id,
                        name=name, sort_name=name, **kw)
    db.add(item)
    db.flush()
    return item


def _set_config(db, key, value):
    row = (db.query(base_models.SystemConfig)
           .filter(base_models.SystemConfig.key == key).first())
    if row is None:
        db.add(base_models.SystemConfig(key=key, value=str(value)))
    else:
        row.value = str(value)
    db.commit()


def _attempt(db, item_id):
    return (db.query(em.EpisodeStillAttempt)
            .filter(em.EpisodeStillAttempt.item_id == item_id).first())


# ---------- 落图主路径 ----------

def test_lands_for_imageless_episode(db, resolver, grab):
    lib = _library(db)
    item = _episode(db, lib, duration_ticks=900 * 10_000_000)
    db.commit()
    assert still.process_item(db, item.id) == "landed"
    db.refresh(item)
    assert item.poster_path and item.poster_path.endswith(".jpg")
    assert os.path.isfile(item.poster_path)
    with open(item.poster_path, "rb") as fh:
        assert fh.read() == BRIGHT
    assert item.primary_image_source == "screenshot"
    assert item.poster_blur_hash  # 落图顺带算占位
    assert item.enrich_status == "done"  # 刮削状态一字未动
    att = _attempt(db, item.id)
    assert att.status == "done" and att.attempts == 1
    assert grab == [300.0]  # 时长 900 秒 → 1/3 处截帧


def test_seek_seconds_rule(db):
    lib = _library(db)
    long_item = _episode(db, lib, "长", duration_ticks=900 * 10_000_000)
    unknown = _episode(db, lib, "未知")
    db.commit()
    assert still.seek_seconds(long_item) == 300.0
    assert still.seek_seconds(unknown) == 10.0


# ---------- 只补完全无图 ----------

def test_skips_when_any_image_present(db, resolver, grab):
    lib = _library(db)
    by_poster = _episode(db, lib, "有海报", poster_path="/x/p.jpg")
    by_url = _episode(db, lib, "有远程图",
                      primary_image_url="https://image.tmdb.org/x.jpg")
    by_backdrop = _episode(db, lib, "只有背景图", backdrop_path="/x/b.jpg")
    by_backdrop_url = _episode(
        db, lib, "只有远程背景",
        backdrop_image_url="https://image.tmdb.org/y.jpg")
    db.commit()
    for item in (by_poster, by_url, by_backdrop, by_backdrop_url):
        assert still.process_item(db, item.id) == "skipped"
    assert grab == []  # 有图的永不碰：一次都没截


def test_skips_non_episode_locked_merged(db, resolver, grab):
    lib = _library(db)
    movie = _episode(db, lib, "电影", item_type="movie")
    locked = _episode(db, lib, "锁定集", metadata_locked=True)
    merged = _episode(db, lib, "合并集", merged_into_id=99)
    nofile = _episode(db, lib, "无文件", file_path="")
    iso = _episode(db, lib, "镜像集", container="iso")
    db.commit()
    for item in (movie, locked, merged, nofile, iso):
        assert still.process_item(db, item.id) == "skipped"
    assert grab == []
    assert still.find_candidates(db, 10) == []


def test_find_candidates_only_imageless_episodes(db):
    lib = _library(db)
    target = _episode(db, lib, "目标")
    _episode(db, lib, "有图", poster_path="/x/p.jpg")
    _episode(db, lib, "电影", item_type="movie")
    db.commit()
    found = still.find_candidates(db, 10)
    assert [row.id for row in found] == [target.id]


# ---------- 每集一帧上限 ----------

def test_one_frame_cap_after_landed(db, resolver, grab):
    lib = _library(db)
    item = _episode(db, lib)
    db.commit()
    assert still.process_item(db, item.id) == "landed"
    assert still.process_item(db, item.id) == "skipped"
    assert len(grab) == 1  # 只截过一帧
    assert still.find_candidates(db, 10) == []


# ---------- 失败重试纪律 ----------

def test_failure_retry_next_day_then_give_up(db, resolver, monkeypatch):
    lib = _library(db)
    item = _episode(db, lib)
    db.commit()
    calls = []

    def fail_grab(path, headers, seek, cfg):
        calls.append(seek)
        return None

    monkeypatch.setattr(still, "_grab_frame", fail_grab)
    assert still.process_item(db, item.id) == "failed"
    att = _attempt(db, item.id)
    assert att.attempts == 1 and att.status == "failed"
    # 当天不许再试（不重试轰炸）
    assert still.process_item(db, item.id) == "skipped"
    assert len(calls) == 1
    # 隔日可重试一次
    att.last_attempt_at = datetime.now() - timedelta(days=1)
    db.commit()
    assert still.process_item(db, item.id) == "failed"
    att = _attempt(db, item.id)
    assert att.attempts == 2 and att.status == "given_up"
    # 两次都败：永久放弃，再隔日也不试
    att.last_attempt_at = datetime.now() - timedelta(days=1)
    db.commit()
    assert still.process_item(db, item.id) == "skipped"
    assert len(calls) == 2


def test_unresolvable_input_counts_as_failed(db, monkeypatch, grab):
    lib = _library(db)
    item = _episode(db, lib)
    db.commit()
    monkeypatch.setattr(media_probe, "resolve_probe_input",
                        lambda db_, it: (None, None))
    assert still.process_item(db, item.id) == "failed"
    att = _attempt(db, item.id)
    assert att.attempts == 1 and att.status == "failed"
    assert grab == []  # 地址都解析不出来，不许截帧


# ---------- 黑帧策略 ----------

def test_dark_frame_falls_back_to_half(db, resolver, monkeypatch):
    lib = _library(db)
    item = _episode(db, lib, duration_ticks=900 * 10_000_000)
    db.commit()
    seeks = []

    def dark_then_bright(path, headers, seek, cfg):
        seeks.append(seek)
        return DARK if seek < 400 else BRIGHT

    monkeypatch.setattr(still, "_grab_frame", dark_then_bright)
    assert still.process_item(db, item.id) == "landed"
    assert seeks == [300.0, 450.0]  # 1/3 近黑 → 换 1/2 处
    db.refresh(item)
    with open(item.poster_path, "rb") as fh:
        assert fh.read() == BRIGHT


def test_both_dark_counts_as_failure(db, resolver, monkeypatch):
    lib = _library(db)
    item = _episode(db, lib, duration_ticks=900 * 10_000_000)
    db.commit()
    monkeypatch.setattr(still, "_grab_frame",
                        lambda path, headers, seek, cfg: DARK)
    assert still.process_item(db, item.id) == "failed"
    db.refresh(item)
    assert not item.poster_path  # 黑图不落
    assert _attempt(db, item.id).status == "failed"


# ---------- 每晚上限 / 让路 / 并发闸 ----------

def test_nightly_quota_blocks_without_attempt(db, resolver, grab):
    lib = _library(db)
    other = _episode(db, lib, "别人")
    target = _episode(db, lib, "目标")
    db.add(em.EpisodeStillAttempt(
        item_id=other.id, attempts=1, status="done",
        last_attempt_at=datetime.now()))
    _set_config(db, still.KEY_NIGHTLY_LIMIT, 1)
    db.commit()
    assert still.process_item(db, target.id) == "quota"
    assert _attempt(db, target.id) is None  # 没记尝试
    assert grab == []


def test_foreground_yield_records_nothing(db, resolver, grab, monkeypatch):
    lib = _library(db)
    item = _episode(db, lib)
    db.commit()
    monkeypatch.setattr(foreground_activity, "active",
                        lambda *a, **k: True)
    assert still.process_item(db, item.id) == "yielded"
    assert _attempt(db, item.id) is None
    assert grab == []


def test_concurrency_gate_busy_records_nothing(db, resolver, grab):
    lib = _library(db)
    item = _episode(db, lib)
    db.commit()
    gate = still._gate(1)
    assert gate.acquire(blocking=False)
    try:
        assert still.process_item(db, item.id) == "busy"
    finally:
        gate.release()
    assert _attempt(db, item.id) is None
    assert grab == []


def test_run_round_respects_nightly_limit(db, resolver, grab):
    lib = _library(db)
    items = [_episode(db, lib, f"第{i}集") for i in range(3)]
    _set_config(db, still.KEY_NIGHTLY_LIMIT, 2)
    db.commit()
    counts = still.run_round(db)
    assert counts["landed"] == 2
    landed = [it for it in items if it.poster_path]
    assert len(landed) == 2  # 第三条受上限约束，本轮没碰


def test_run_round_disabled_switch(db, resolver, grab):
    lib = _library(db)
    _episode(db, lib)
    _set_config(db, still.KEY_ENABLED, "false")
    db.commit()
    counts = still.run_round(db)
    assert counts["landed"] == 0
    assert grab == []


# ---------- 配置与注册 ----------

def test_config_defaults_and_clamps(db):
    cfg = still.resolve_config(db)
    assert cfg[still.KEY_ENABLED] is True
    assert cfg[still.KEY_NIGHTLY_LIMIT] == 100
    assert cfg[still.KEY_TIMEOUT_SEC] == 30
    assert cfg[still.KEY_PROBE_MB] == 8
    assert cfg[still.KEY_CONCURRENCY] == 1
    _set_config(db, still.KEY_NIGHTLY_LIMIT, 99999)
    _set_config(db, still.KEY_ENABLED, "false")
    cfg = still.resolve_config(db)
    assert cfg[still.KEY_NIGHTLY_LIMIT] == 2000  # 脏值钳回上限
    assert cfg[still.KEY_ENABLED] is False


def test_config_schema_registered():
    from backend import config_service

    family = config_service.SCHEMAS["episode_still"]
    assert set(family) == {
        "episode_still_enabled", "episode_still_nightly_limit",
        "episode_still_timeout_sec", "episode_still_probe_mb",
        "episode_still_concurrency",
    }
    assert family["episode_still_nightly_limit"] == ("int", 0, 2000)


def test_registered_in_background_tasks():
    from backend import background_tasks as bt

    assert "episode_still_worker" in bt.task_names(bt.CONTEXT_WORKER)
    assert "episode_still_worker" not in bt.task_names(bt.CONTEXT_MONOLITH)
