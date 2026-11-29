"""片头片尾识别一期（NovaEmby 借鉴 2）回归测试。

覆盖设计稿 design-2-intro-skip.md 一期范围：
- ffprobe 章节解析（-show_chapters）与 chapters_json 落点形状；
- 章节名派生（intro / recap / outro 模式匹配，无名章节不派生，outro 终点取时长）；
- 同步语义：重探替换 chapter 来源、被 suppressed 的片段不复活、manual 行不受影响；
- 下发优先级 manual > fixed > chapter > theintrodb / introdb > fingerprint（§3.5）；
- 主通道 Chapters + MarkerType 组装（真实章节 + IntroStart/IntroEnd/CreditsStart；
  recap / preview 不进主通道）；开关关时只剩真实章节；
- 探测写回 write_back：落 chapters_json 并派生，同文件多行（siblings）同步；
- HTTP：GET /MediaSegments 信封与类型过滤、outro 终点补时长；
  IntroMarkers 读（登录可见）/ 写（仅管理员）/ suppress；
  管理端 /api/admin/media-segments 同口径。
"""
import os

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import json
import uuid
from types import SimpleNamespace

import pytest

from backend import models as base_models
from backend.database import SessionLocal, init_db
from backend.emby_server import api as emby_api
from backend.emby_server import media_probe
from backend.emby_server import media_segments as ms
from backend.emby_server import models as em
from backend.emby_server import scanner

init_db()

TICKS = 10_000_000
DUR = 1440 * TICKS  # 24 分钟一集


def _guid():
    return uuid.uuid4().hex


@pytest.fixture()
def db():
    s = SessionLocal()
    try:
        yield s
    finally:
        s.close()


def _mk_lib(db, name="片段测试库"):
    lib = em.Library(guid=_guid(), name=name, collection_type="tvshows",
                     is_enabled=True)
    db.add(lib)
    db.flush()
    return lib


def _mk_episode(db, lib, name="第 1 集", duration=DUR, **kw):
    fields = dict(guid=_guid(), library_id=lib.id, item_type="episode",
                  name=name, duration_ticks=duration,
                  file_path=f"mount://3/剧集/{name}.mkv", container="mkv")
    fields.update(kw)
    ep = em.MediaItem(**fields)
    db.add(ep)
    db.flush()
    return ep


def _cleanup_items(db, lib):
    ids = [r[0] for r in db.query(em.MediaItem.id)
           .filter(em.MediaItem.library_id == lib.id).all()]
    if ids:
        db.query(em.MediaSegment).filter(
            em.MediaSegment.item_id.in_(ids)).delete(synchronize_session=False)
        db.query(em.MediaItem).filter(em.MediaItem.id.in_(ids)).delete(
            synchronize_session=False)
    db.query(em.Library).filter(em.Library.id == lib.id).delete()
    db.commit()


@pytest.fixture()
def seed(db):
    lib = _mk_lib(db)
    ep = _mk_episode(db, lib)
    db.commit()
    yield {"lib": lib, "ep": ep}
    _cleanup_items(db, lib)


# ---------------- 章节解析与派生（纯函数） ----------------

def test_parse_ffprobe_chapters():
    data = {"chapters": [
        {"start_time": "0.000000", "tags": {"title": "Opening"}},
        {"start_time": "90.500000", "tags": {"title": "Episode"}},
        {"start_time": "1320.000000", "tags": {}},
    ]}
    out = ms.parse_ffprobe_chapters(data)
    assert out == [
        {"name": "Opening", "start_ticks": 0},
        {"name": "Episode", "start_ticks": 905_000_000},
        {"name": "", "start_ticks": 13_200_000_000},
    ]
    assert ms.parse_ffprobe_chapters({}) == []
    assert ms.parse_ffprobe_chapters({"chapters": None}) == []


def test_derive_segments_from_named_chapters():
    chapters = [
        {"name": "Opening", "start_ticks": 0},
        {"name": "Episode", "start_ticks": 90 * TICKS},
        {"name": "Ending", "start_ticks": 1320 * TICKS},
    ]
    segs = ms.derive_segments_from_chapters(chapters, DUR)
    by_type = {s["segment_type"]: s for s in segs}
    assert by_type["intro"]["start_ticks"] == 0
    assert by_type["intro"]["end_ticks"] == 90 * TICKS
    assert by_type["outro"]["start_ticks"] == 1320 * TICKS
    assert by_type["outro"]["end_ticks"] == DUR  # 片尾终点取时长


def test_derive_recap_and_chinese_names():
    chapters = [
        {"name": "前情提要", "start_ticks": 0},
        {"name": "片头", "start_ticks": 60 * TICKS},
        {"name": "正片", "start_ticks": 150 * TICKS},
        {"name": "片尾", "start_ticks": 1380 * TICKS},
    ]
    segs = ms.derive_segments_from_chapters(chapters, DUR)
    by_type = {s["segment_type"]: s for s in segs}
    assert by_type["recap"]["end_ticks"] == 60 * TICKS
    assert by_type["intro"]["start_ticks"] == 60 * TICKS
    assert by_type["outro"]["start_ticks"] == 1380 * TICKS


def test_derive_unnamed_chapters_yield_nothing():
    chapters = [
        {"name": "Chapter 1", "start_ticks": 0},
        {"name": "Chapter 2", "start_ticks": 600 * TICKS},
        {"name": "", "start_ticks": 1200 * TICKS},
    ]
    assert ms.derive_segments_from_chapters(chapters, DUR) == []


# ---------------- 同步与优先级 ----------------

def test_sync_chapter_segments_and_winning(db, seed):
    ep = seed["ep"]
    chapters = [
        {"name": "Opening", "start_ticks": 0},
        {"name": "Episode", "start_ticks": 90 * TICKS},
        {"name": "Ending", "start_ticks": 1320 * TICKS},
    ]
    ms.sync_chapter_segments(db, ep, chapters)
    db.commit()
    rows = db.query(em.MediaSegment).filter_by(item_id=ep.id).all()
    assert {r.segment_type for r in rows} == {"intro", "outro"}
    assert all(r.source == "chapter" for r in rows)
    win = {s.segment_type: s for s in ms.winning_segments(db, ep)}
    assert win["intro"].start_ticks == 0
    assert win["outro"].end_ticks == DUR


def test_sync_replaces_stale_chapter_rows(db, seed):
    ep = seed["ep"]
    ms.sync_chapter_segments(db, ep, [
        {"name": "Opening", "start_ticks": 0},
        {"name": "Episode", "start_ticks": 90 * TICKS},
    ])
    db.commit()
    # 重探：片头位置变了，且多出片尾
    ms.sync_chapter_segments(db, ep, [
        {"name": "Opening", "start_ticks": 5 * TICKS},
        {"name": "Episode", "start_ticks": 100 * TICKS},
        {"name": "Credits", "start_ticks": 1300 * TICKS},
    ])
    db.commit()
    rows = db.query(em.MediaSegment).filter_by(
        item_id=ep.id, source="chapter").all()
    by_type = {r.segment_type: r for r in rows}
    assert by_type["intro"].start_ticks == 5 * TICKS
    assert by_type["outro"].start_ticks == 1300 * TICKS


def test_suppressed_chapter_segment_not_resurrected(db, seed):
    ep = seed["ep"]
    chapters = [
        {"name": "Opening", "start_ticks": 0},
        {"name": "Episode", "start_ticks": 90 * TICKS},
    ]
    ms.sync_chapter_segments(db, ep, chapters)
    db.commit()
    intro = db.query(em.MediaSegment).filter_by(
        item_id=ep.id, segment_type="intro").one()
    ms.set_suppressed(db, intro, True)
    db.commit()
    # 被禁用的片段不下发
    assert ms.winning_segments(db, ep) == []
    # 重探不得把被禁用的片段复活（仍是 suppressed、仍不下发）
    ms.sync_chapter_segments(db, ep, chapters)
    db.commit()
    row = db.query(em.MediaSegment).filter_by(
        item_id=ep.id, segment_type="intro").one()
    assert row.is_suppressed is True
    assert ms.winning_segments(db, ep) == []


def test_manual_wins_over_chapter_and_survives_sync(db, seed):
    ep = seed["ep"]
    manual = ms.create_manual_segment(db, ep, "intro", 60 * TICKS, 150 * TICKS)
    db.commit()
    ms.sync_chapter_segments(db, ep, [
        {"name": "Opening", "start_ticks": 0},
        {"name": "Episode", "start_ticks": 90 * TICKS},
    ])
    db.commit()
    win = {s.segment_type: s for s in ms.winning_segments(db, ep)}
    assert win["intro"].id == manual.id
    assert win["intro"].start_ticks == 60 * TICKS
    # manual 行本身没被同步动过
    row = db.query(em.MediaSegment).filter_by(id=manual.id).one()
    assert row.source == "manual" and row.end_ticks == 150 * TICKS


# ---------------- 主通道组装 ----------------

def _seed_segments(db, ep):
    ep.chapters_json = json.dumps([
        {"name": "Opening", "start_ticks": 0},
        {"name": "Episode", "start_ticks": 90 * TICKS},
        {"name": "Ending", "start_ticks": 1320 * TICKS},
    ])
    ms.create_manual_segment(db, ep, "intro", 60 * TICKS, 150 * TICKS)
    ms.sync_chapter_segments(db, ep, [
        {"name": "Opening", "start_ticks": 0},
        {"name": "Episode", "start_ticks": 90 * TICKS},
        {"name": "Ending", "start_ticks": 1320 * TICKS},
    ])
    db.commit()


def test_chapters_dto_markers(db, seed):
    ep = seed["ep"]
    _seed_segments(db, ep)
    dto = emby_api._chapters_for_item(db, ep)
    markers = {(c["Name"], c["MarkerType"]): c["StartPositionTicks"] for c in dto}
    # 真实章节在场
    assert ("Opening", "Chapter") in markers
    assert ("Episode", "Chapter") in markers
    # manual 片头胜出 → IntroStart/IntroEnd 用 manual 的起止
    assert markers[("Intro", "IntroStart")] == 60 * TICKS
    assert markers[("Intro", "IntroEnd")] == 150 * TICKS
    # 片尾只有 CreditsStart（Emby 枚举没有 CreditsEnd）
    assert markers[("Credits", "CreditsStart")] == 1320 * TICKS
    assert not any(c["MarkerType"] == "CreditsEnd" for c in dto)
    # 按起点排序
    starts = [c["StartPositionTicks"] for c in dto]
    assert starts == sorted(starts)


def test_chapters_dto_recap_not_in_main_channel(db, seed):
    ep = seed["ep"]
    ms.create_manual_segment(db, ep, "recap", 0, 60 * TICKS)
    db.commit()
    dto = emby_api._chapters_for_item(db, ep)
    assert dto == []  # recap 无 Emby MarkerType 对应值，主通道不下发


def test_chapters_dto_switch_off_only_real_chapters(db, seed, monkeypatch):
    ep = seed["ep"]
    _seed_segments(db, ep)
    monkeypatch.setattr(ms, "media_segments_enabled", lambda db_: False)
    dto = emby_api._chapters_for_item(db, ep)
    assert dto and all(c["MarkerType"] == "Chapter" for c in dto)


# ---------------- 探测写回 ----------------

def test_probe_metadata_extracts_chapters(db, monkeypatch):
    canned = {
        "format": {"duration": "1440.0", "size": "1000", "bit_rate": "8000"},
        "streams": [],
        "chapters": [
            {"start_time": "0.000000", "tags": {"title": "Opening"}},
            {"start_time": "90.000000", "tags": {"title": "Episode"}},
        ],
    }
    monkeypatch.setattr(scanner, "_ffprobe", lambda *a, **k: canned)
    info = scanner.probe_metadata("/tmp/whatever.mkv", size=0, container="mkv")
    assert info["chapters"] == [
        {"name": "Opening", "start_ticks": 0},
        {"name": "Episode", "start_ticks": 90 * TICKS},
    ]


def test_write_back_applies_chapters_and_sibling(db, seed):
    ep = seed["ep"]
    sib = _mk_episode(db, seed["lib"], name="第 1 集（同文件行）",
                      file_path=ep.file_path, probe_status="pending")
    db.commit()
    probe = {
        "duration_ticks": DUR, "bitrate": 8000, "width": 1920, "height": 1080,
        "video_codec": "HEVC", "audio_codec": "AAC", "streams": [],
        "chapters": [
            {"name": "Opening", "start_ticks": 0},
            {"name": "Episode", "start_ticks": 90 * TICKS},
            {"name": "Ending", "start_ticks": 1320 * TICKS},
        ],
    }
    media_probe.write_back(db, ep, probe)
    db.refresh(ep)
    assert json.loads(ep.chapters_json)[0]["name"] == "Opening"
    types = {r.segment_type for r in db.query(em.MediaSegment)
             .filter_by(item_id=ep.id).all()}
    assert types == {"intro", "outro"}
    # 同文件行同步拿到章节与派生片段，避免重复探测
    db.refresh(sib)
    assert sib.chapters_json == ep.chapters_json
    sib_types = {r.segment_type for r in db.query(em.MediaSegment)
                 .filter_by(item_id=sib.id).all()}
    assert sib_types == {"intro", "outro"}


# ---------------- HTTP：MediaSegments / IntroMarkers / 管理端 ----------------

PW = "seg-test-pw"


@pytest.fixture()
def http_seed(db):
    from backend.security import hash_password
    lib = _mk_lib(db, name="片段HTTP库")
    suffix = uuid.uuid4().hex[:8]
    viewer = base_models.WebUser(username=f"seg_viewer_{suffix}", is_active=True,
                                 is_staff=False,
                                 password_hash=hash_password(PW))
    admin = base_models.WebUser(username=f"seg_admin_{suffix}", is_active=True,
                                is_staff=True, admin_role="super",
                                password_hash=hash_password(PW))
    db.add_all([viewer, admin])
    db.flush()
    ep = _mk_episode(db, lib, name="HTTP 第 1 集")
    ep.chapters_json = json.dumps([
        {"name": "Opening", "start_ticks": 0},
        {"name": "Episode", "start_ticks": 90 * TICKS},
        {"name": "Ending", "start_ticks": 1320 * TICKS},
    ])
    db.flush()
    manual = ms.create_manual_segment(db, ep, "intro", 60 * TICKS, 150 * TICKS)
    ms.sync_chapter_segments(db, ep, [
        {"name": "Opening", "start_ticks": 0},
        {"name": "Episode", "start_ticks": 90 * TICKS},
        {"name": "Ending", "start_ticks": 1320 * TICKS},
    ])
    db.commit()
    outro = db.query(em.MediaSegment).filter_by(
        item_id=ep.id, segment_type="outro").one()
    data = {"lib": lib, "ep": ep, "viewer": viewer, "admin": admin,
            "manual_id": manual.id, "outro_id": outro.id}
    yield data
    _cleanup_items(db, lib)
    # 共享测试库里可能残留指向这两个 id 的站内信/线路偏好孤行：别的用例
    # bulk 删用户后消息行留了下来，而 SQLite 会复用已删用户的 id，新用户
    # 恰好拿到它，就在 backref 集合里“继承”了这些孤行。直接 ORM 删用户
    # 时 SQLAlchemy 会把孤行外键置 NULL，但 station_messages.to_user_id
    # 与 user_play_lines.user_id 都是 NOT NULL，teardown commit 就炸
    # IntegrityError（#572/#574 冒烟红过同一项）。先按 id 精准删掉这些
    # 行（synchronize_session=False，不碰 identity map），再删用户就
    # 不会再触发置空。
    user_ids = [viewer.id, admin.id]
    db.query(base_models.StationMessage).filter(
        (base_models.StationMessage.to_user_id.in_(user_ids))
        | (base_models.StationMessage.from_user_id.in_(user_ids))
    ).delete(synchronize_session=False)
    db.query(base_models.UserPlayLine).filter(
        base_models.UserPlayLine.user_id.in_(user_ids)
    ).delete(synchronize_session=False)
    for u in (viewer, admin):
        row = db.query(base_models.WebUser).filter_by(id=u.id).first()
        if row:
            db.delete(row)
    db.commit()


@pytest.fixture()
def client(db):
    from fastapi.testclient import TestClient

    from backend.database import get_db
    from backend.main import app

    app.dependency_overrides[get_db] = lambda: SessionLocal()
    try:
        yield TestClient(app, raise_server_exceptions=False)
    finally:
        app.dependency_overrides.clear()


def _as(client, user):
    from backend.emby_server.auth import get_emby_user
    from backend.main import app

    app.dependency_overrides[get_emby_user] = lambda: user
    return client


def _off():
    from backend.emby_server.auth import get_emby_user
    from backend.main import app

    app.dependency_overrides.pop(get_emby_user, None)


def test_media_segments_envelope(client, http_seed):
    ep = http_seed["ep"]
    _as(client, http_seed["viewer"])
    try:
        r = client.get(f"/emby/MediaSegments/{ep.guid}")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["TotalRecordCount"] == 2
        assert body["StartIndex"] == 0
        by_type = {i["Type"]: i for i in body["Items"]}
        # manual 片头胜出
        assert by_type["Intro"]["StartTicks"] == 60 * TICKS
        assert by_type["Intro"]["EndTicks"] == 150 * TICKS
        assert by_type["Intro"]["ItemId"] == ep.guid
        # outro 终点由时长补齐
        assert by_type["Outro"]["StartTicks"] == 1320 * TICKS
        assert by_type["Outro"]["EndTicks"] == DUR
    finally:
        _off()


def test_media_segments_type_filter(client, http_seed):
    ep = http_seed["ep"]
    _as(client, http_seed["viewer"])
    try:
        r = client.get(f"/emby/MediaSegments/{ep.guid}",
                       params={"includeSegmentTypes": "Intro"})
        assert r.status_code == 200, r.text
        types = [i["Type"] for i in r.json()["Items"]]
        assert types == ["Intro"]
    finally:
        _off()


def test_media_segments_requires_login(client, http_seed):
    r = client.get(f"/emby/MediaSegments/{http_seed['ep'].guid}")
    assert r.status_code in (401, 403)


def test_intro_markers_read_and_write_permissions(client, http_seed):
    ep = http_seed["ep"]
    # 普通用户可读
    _as(client, http_seed["viewer"])
    try:
        r = client.get(f"/emby/Items/{ep.guid}/IntroMarkers")
        assert r.status_code == 200, r.text
        # 全部行：manual intro + chapter intro + chapter outro
        assert len(r.json()["Items"]) == 3
        # 普通用户不可写
        r = client.post(f"/emby/Items/{ep.guid}/IntroMarkers", json={
            "segment_type": "recap", "start_ticks": 0, "end_ticks": 30 * TICKS})
        assert r.status_code == 403, r.text
        r = client.delete(
            f"/emby/Items/{ep.guid}/IntroMarkers/{http_seed['manual_id']}")
        assert r.status_code == 403, r.text
    finally:
        _off()
    # 管理员可写
    _as(client, http_seed["admin"])
    try:
        r = client.post(f"/emby/Items/{ep.guid}/IntroMarkers", json={
            "segment_type": "recap", "start_ticks": 0, "end_ticks": 30 * TICKS})
        assert r.status_code == 200, r.text
        recap_id = r.json()["Id"]
        r = client.get(f"/emby/MediaSegments/{ep.guid}")
        assert "Recap" in {i["Type"] for i in r.json()["Items"]}
        r = client.delete(f"/emby/Items/{ep.guid}/IntroMarkers/{recap_id}")
        assert r.status_code == 200, r.text
        r = client.get(f"/emby/MediaSegments/{ep.guid}")
        assert "Recap" not in {i["Type"] for i in r.json()["Items"]}
    finally:
        _off()


def test_intro_markers_suppress_flow(client, http_seed, db):
    ep = http_seed["ep"]
    _as(client, http_seed["admin"])
    try:
        r = client.post(
            f"/emby/Items/{ep.guid}/IntroMarkers/{http_seed['outro_id']}/suppress",
            json={"is_suppressed": True})
        assert r.status_code == 200, r.text
        r = client.get(f"/emby/MediaSegments/{ep.guid}")
        assert "Outro" not in {i["Type"] for i in r.json()["Items"]}
        r = client.post(
            f"/emby/Items/{ep.guid}/IntroMarkers/{http_seed['outro_id']}/suppress",
            json={"is_suppressed": False})
        assert r.status_code == 200, r.text
        r = client.get(f"/emby/MediaSegments/{ep.guid}")
        assert "Outro" in {i["Type"] for i in r.json()["Items"]}
    finally:
        _off()


def test_admin_media_segments_api(client, http_seed, db):
    from backend.emby_server.portal import require_staff
    from backend.main import app

    ep = http_seed["ep"]
    app.dependency_overrides[require_staff] = lambda: http_seed["admin"]
    try:
        base = f"/api/admin/media-segments/items/{ep.guid}/segments"
        r = client.get(base)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["item"]["guid"] == ep.guid
        assert len(body["items"]) == 3  # manual intro + chapter intro/outro
        assert len(body["winning"]) == 2  # 下发胜出：manual intro + chapter outro
        r = client.post(base, json={
            "segment_type": "preview", "start_ticks": 1400 * TICKS,
            "end_ticks": 1430 * TICKS})
        assert r.status_code == 200, r.text
        new_id = r.json()["Id"]
        r = client.delete(f"/api/admin/media-segments/segments/{new_id}")
        assert r.status_code == 200, r.text
        r = client.get(base)
        assert len(r.json()["items"]) == 3
        # suppress 经管理端同样生效
        r = client.post(
            f"/api/admin/media-segments/segments/{http_seed['outro_id']}/suppress",
            json={"is_suppressed": True})
        assert r.status_code == 200, r.text
        db.expire_all()  # API 侧是另一个会话写的，强制回读
        row = db.query(em.MediaSegment).filter_by(
            id=http_seed["outro_id"]).one()
        assert row.is_suppressed is True
    finally:
        app.dependency_overrides.pop(require_staff, None)
