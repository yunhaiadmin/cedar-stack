"""路径显示名映射（扫库/入库播报展示层）：配了显示名换名、没配原样、最长前缀优先。

口径（2026-11-29 NovaEmby 借鉴清单「扫库通知路径映射」小单）：
- 挂载级显示名 = storage_mounts.name（本来就有、管理端可改）；
- 来源级显示名 = library_sources.display_name（本单新增，优先于挂载名）；
- 替换只发生在通知文案组装/发送前，入库与扫描逻辑一字不动；
- 没有任何配置命中的路径原样返回，不许截断、不许编造。
"""
import sys

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, "/opt/aetrix-portal")

from backend import models as base_models
from backend.emby_server import models as emby_models
from backend.emby_server import mount_sources, path_alias


@pytest.fixture()
def db():
    engine = create_engine("sqlite:///:memory:")
    base_models.Base.metadata.create_all(engine)
    emby_models.Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _mount(db, mid, name, path=""):
    m = emby_models.StorageMount(id=mid, name=name, path=path,
                                 mount_type="rclone")
    db.add(m)
    db.commit()
    return m


def _source(db, library_id, mount_id, sub_path, display_name=""):
    row = emby_models.LibrarySource(
        library_id=library_id, mount_id=mount_id, sub_path=sub_path,
        display_name=display_name)
    db.add(row)
    db.commit()
    return row


def _library(db, lib_id=1, paths="", mount_ids=""):
    lib = emby_models.Library(id=lib_id, guid=f"g{lib_id}", name="测试库",
                              paths=paths, mount_ids=mount_ids)
    db.add(lib)
    db.commit()
    return lib


# ---------------- alias_path：单条路径 ----------------

def test_source_display_name_replaces_mount_prefix(db):
    _mount(db, 1, "MP挂载")
    _source(db, 1, 1, "/MoviePilot/剧集/国产剧", "MP国产剧")
    rules = path_alias.build_alias_rules(db)
    out = path_alias.alias_path(
        "mount://1/MoviePilot/剧集/国产剧/金昭玉醉/第01集.mkv", rules)
    assert out == "MP国产剧/金昭玉醉/第01集.mkv"


def test_mount_name_used_when_source_has_no_display_name(db):
    _mount(db, 2, "云海盘")
    _source(db, 1, 2, "/video/剧集/国产剧", "")
    rules = path_alias.build_alias_rules(db)
    out = path_alias.alias_path("mount://2/video/剧集/国产剧/x.mkv", rules)
    assert out == "云海盘/video/剧集/国产剧/x.mkv"


def test_source_display_name_wins_over_mount_name(db):
    _mount(db, 1, "MP挂载")
    _source(db, 1, 1, "/MoviePilot", "MP专区")
    rules = path_alias.build_alias_rules(db)
    out = path_alias.alias_path("mount://1/MoviePilot/电影/a.mkv", rules)
    assert out == "MP专区/电影/a.mkv"


def test_root_source_display_name(db):
    _mount(db, 1, "MP挂载")
    _source(db, 1, 1, "/", "MP全库")
    rules = path_alias.build_alias_rules(db)
    assert path_alias.alias_path("mount://1/剧集/x.mkv", rules) == "MP全库/剧集/x.mkv"
    # 路径正好等于来源根本身 → 只剩显示名
    assert path_alias.alias_path("mount://1", rules) == "MP全库"


def test_local_source_display_name(db):
    _source(db, 1, None, "/mnt/dl/电影", "下载盘电影")
    rules = path_alias.build_alias_rules(db)
    out = path_alias.alias_path("/mnt/dl/电影/b.mkv", rules)
    assert out == "下载盘电影/b.mkv"


def test_unconfigured_paths_unchanged(db):
    _mount(db, 1, "MP挂载")
    rules = path_alias.build_alias_rules(db)
    # 没配的挂载 id、没配的本机路径，一字不动
    assert path_alias.alias_path("mount://9/whatever/x.mkv", rules) == "mount://9/whatever/x.mkv"
    assert path_alias.alias_path("/other/dir/x.mkv", rules) == "/other/dir/x.mkv"
    # 相似但不同的挂载不能误伤（mount://1 不能吃掉 mount://12）
    assert path_alias.alias_path("mount://12/a.mkv", rules) == "mount://12/a.mkv"


def test_mount_path_prefix_also_aliased(db):
    _mount(db, 3, "谷歌盘", path="drive:0AERshared")
    rules = path_alias.build_alias_rules(db)
    assert path_alias.alias_path("drive:0AERshared", rules) == "谷歌盘"


def test_empty_display_name_means_no_rule(db):
    _mount(db, 1, "MP挂载")
    _source(db, 1, 1, "/MoviePilot", "   ")
    rules = path_alias.build_alias_rules(db)
    # 显示名空白 = 没配 → 回落挂载名
    out = path_alias.alias_path("mount://1/MoviePilot/x.mkv", rules)
    assert out == "MP挂载/MoviePilot/x.mkv"


# ---------------- alias_text：整段文案 ----------------

def test_alias_text_replaces_embedded_paths(db):
    _mount(db, 1, "MP挂载")
    _source(db, 1, 1, "/MoviePilot/剧集/国产剧", "MP国产剧")
    rules = path_alias.build_alias_rules(db)
    text = "来源 mount://1/MoviePilot/剧集/国产剧 已扫完，另一条 /mnt/未配/x.mkv 失败"
    out = path_alias.alias_text(text, rules)
    assert "mount://" not in out
    assert "MP国产剧 已扫完" in out
    assert "/mnt/未配/x.mkv" in out  # 没配的原样


def test_alias_text_without_paths_is_identity(db):
    _mount(db, 1, "MP挂载")
    rules = path_alias.build_alias_rules(db)
    text = "扫描完成 · 新增 3 · 更新 1"
    assert path_alias.alias_text(text, rules) == text


def test_alias_text_with_db_swallows_errors():
    # db 不可用时原样返回，通知链路绝不能因为别名失败而挂
    assert path_alias.alias_text_with_db(None, "mount://1/x") == "mount://1/x"


# ---------------- write_library_sources：显示名保全 ----------------

def test_write_library_sources_preserves_display_name(db):
    lib = _library(db, 1, paths="mount://1/MoviePilot/剧集/国产剧")
    mount_sources.write_library_sources(
        db, lib, ["mount://1/MoviePilot/剧集/国产剧"], [])
    db.commit()
    row = db.query(emby_models.LibrarySource).filter_by(library_id=1).one()
    row.display_name = "MP国产剧"
    db.commit()
    # 管理端再次保存（全量重写来源行）→ 显示名不许丢
    mount_sources.write_library_sources(
        db, lib, ["mount://1/MoviePilot/剧集/国产剧"], [])
    db.commit()
    row = db.query(emby_models.LibrarySource).filter_by(library_id=1).one()
    assert row.display_name == "MP国产剧"


def test_write_library_sources_applies_submitted_display_names(db):
    lib = _library(db, 1)
    mount_sources.write_library_sources(
        db, lib, ["mount://1/MoviePilot/剧集/国产剧", "/mnt/dl/电影"], [],
        display_names={(1, "/MoviePilot/剧集/国产剧"): "MP国产剧",
                       (None, "/mnt/dl/电影"): "下载盘电影"})
    db.commit()
    rows = {(r.mount_id, r.sub_path): r.display_name
            for r in db.query(emby_models.LibrarySource).filter_by(library_id=1)}
    assert rows[(1, "/MoviePilot/剧集/国产剧")] == "MP国产剧"
    assert rows[(None, "/mnt/dl/电影")] == "下载盘电影"
    # 显式传空串 = 清掉显示名
    mount_sources.write_library_sources(
        db, lib, ["mount://1/MoviePilot/剧集/国产剧"], [],
        display_names={(1, "/MoviePilot/剧集/国产剧"): ""})
    db.commit()
    row = db.query(emby_models.LibrarySource).filter_by(library_id=1).one()
    assert row.display_name == ""
