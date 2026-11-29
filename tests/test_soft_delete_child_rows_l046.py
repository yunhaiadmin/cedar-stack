"""L-046：删条目子表清单漏新 FK 子表，删条目/删库/purge 撞 PG 外键 500。

``delete_item_child_rows`` 的 docstring 明文“新增指向 emby_items 的 FK 子表
时只改这里”，但 #564 动态库成员（``emby_dynamic_library_items``）与 #565
片头片尾（``emby_media_segments``）没进清单，另两张同类旧表
（``danmaku_comments``、``user_nextup_dismissals``）也不在清单内。
三处调用方（portal 单条删除 / portal 删库分批 / scanner purge）都是
先调它再 bulk DELETE（bulk 绕过 ORM cascade），漏表即撞键。
复现（修前，scratch PG）：
  update or delete on table "emby_items" violates foreign key constraint
  "emby_dynamic_library_items_item_id_fkey"

涉 FK 的用例走真 PG（``DATABASE_URL=<redacted>，与
``test_refill_count_pg_1124.py`` 同口径；无 PG 时跳过。SQLite 下外键默认
不强制，旧的 FK-ON SQLite 夹具虽能模拟，但本文件按任务书走 PG 证明。
守卫用例是纯内省，不依赖 PG，任何环境都跑。
"""
from __future__ import annotations

import inspect
import os
import re
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from backend import models
from backend.emby_server import models as em
from backend.emby_server import soft_delete


def _pg_url():
    """真 PG 的 DATABASE_URL；非 PG 返回 None（调用方跳过）。"""
    url = os.environ.get("DATABASE_URL", "")
    if not url.startswith("postgresql"):
        return None
    if url.startswith("postgresql://"):
        # 与 backend/database.py 同一口径：没装 psycopg(v3) 就显式走 psycopg2
        try:
            import psycopg  # noqa: F401
        except ImportError:
            url = "postgresql+psycopg2://" + url[len("postgresql://"):]
    return url


@pytest.fixture(scope="module")
def pg_engine():
    url = _pg_url()
    if url is None:
        pytest.skip("需要真 PG（DATABASE_URL=<redacted>")
    engine = create_engine(url)
    with engine.begin() as conn:
        # trigram GIN 索引依赖 pg_trgm；与复现脚本同口径先装扩展
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS btree_gin"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pgcrypto"))
    models.Base.metadata.create_all(engine, checkfirst=True)
    em.Base.metadata.create_all(engine, checkfirst=True)
    yield engine
    engine.dispose()


@pytest.fixture()
def db(pg_engine):
    session = sessionmaker(bind=pg_engine)()
    yield session
    session.rollback()
    session.close()


def _seed_with_four_child_rows(s, suffix):
    """一个条目 + 四张漏清单表各一行；返回 (item_id, lib_id, dyn_id, user_id)。"""
    user = models.WebUser(username=f"l046-user-{suffix}", password_hash="x",
                          is_active=True)
    s.add(user)
    s.flush()
    lib = em.Library(name="L046 库", guid=f"l046-lib-{suffix}")
    s.add(lib)
    s.flush()
    dyn = em.Library(name="L046 动态库", guid=f"l046-dyn-{suffix}",
                     kind="dynamic")
    s.add(dyn)
    s.flush()
    item = em.MediaItem(library_id=lib.id, name="L046 测试片",
                        item_type="movie", guid=f"l046-item-{suffix}")
    s.add(item)
    s.flush()
    s.add(em.DynamicLibraryItem(library_id=dyn.id, item_id=item.id, rank=1))
    s.add(em.MediaSegment(item_id=item.id, segment_type="intro",
                          start_ticks=0, end_ticks=600000000, source="manual"))
    s.add(em.DanmakuComment(item_id=item.id, user_id=user.id, text="hi",
                            position_seconds=10))
    s.add(em.UserNextUpDismissal(series_id=item.id, user_id=user.id,
                                 dismissed_episode_guid=f"l046-ep-{suffix}"))
    s.commit()
    return item.id, lib.id, dyn.id, user.id


def _cleanup(s, item_id, lib_id, dyn_id, user_id):
    """按 FK 安全顺序清掉本用例种子行（子表 → 条目 → 库 → 用户）。"""
    s.query(em.DynamicLibraryItem).filter(
        em.DynamicLibraryItem.item_id == item_id).delete(
            synchronize_session=False)
    s.query(em.MediaSegment).filter(
        em.MediaSegment.item_id == item_id).delete(synchronize_session=False)
    s.query(em.DanmakuComment).filter(
        em.DanmakuComment.item_id == item_id).delete(synchronize_session=False)
    s.query(em.UserNextUpDismissal).filter(
        em.UserNextUpDismissal.series_id == item_id).delete(
            synchronize_session=False)
    s.query(em.MediaItem).filter(em.MediaItem.id == item_id).delete(
        synchronize_session=False)
    s.query(em.Library).filter(
        em.Library.id.in_([lib_id, dyn_id])).delete(synchronize_session=False)
    s.query(models.WebUser).filter(models.WebUser.id == user_id).delete(
        synchronize_session=False)
    s.commit()


@pytest.mark.skipif(_pg_url() is None, reason="需要真 PG（DATABASE_URL=<redacted>")
def test_delete_item_with_four_new_child_rows_pg(db):
    """修前红：四张表任一漏清，bulk DELETE 即撞 PG 外键；修后四表全清、条目删干净。"""
    suffix = uuid.uuid4().hex[:8]
    item_id, lib_id, dyn_id, user_id = _seed_with_four_child_rows(db, suffix)
    try:
        # 与三处调用方同一顺序：先清子表，再 bulk 删条目（绕过 ORM cascade）
        soft_delete.delete_item_child_rows(db, [item_id])
        db.query(em.MediaItem).filter(
            em.MediaItem.id.in_([item_id])).delete(synchronize_session=False)
        db.commit()
        assert db.query(em.MediaItem).filter(
            em.MediaItem.id == item_id).count() == 0
        assert db.query(em.DynamicLibraryItem).filter(
            em.DynamicLibraryItem.item_id == item_id).count() == 0
        assert db.query(em.MediaSegment).filter(
            em.MediaSegment.item_id == item_id).count() == 0
        assert db.query(em.DanmakuComment).filter(
            em.DanmakuComment.item_id == item_id).count() == 0
        assert db.query(em.UserNextUpDismissal).filter(
            em.UserNextUpDismissal.series_id == item_id).count() == 0
    finally:
        _cleanup(db, item_id, lib_id, dyn_id, user_id)


def _covered_child_rows():
    """从 delete_item_child_rows 源码解析清单：{(类名, 列名)}。

    清单是函数内局部元组（models.py 反向 import soft_delete，提不到模块级），
    守卫只能读源码解析；解析为空即直接失败，清单写法变了须同步改这里。
    """
    src = inspect.getsource(soft_delete.delete_item_child_rows)
    covered = set(re.findall(
        r"\(\s*em\.(\w+)\s*,\s*em\.\w+\.(\w+)\s*\)", src))
    assert covered, "清单解析为空：delete_item_child_rows 的清单写法变了，守卫须同步改"
    return covered


def test_child_row_list_covers_all_emby_items_fk_tables():
    """守卫：模型注册表里所有指向 emby_items.id 的 FK 子表都须进清单。

    以后新增 FK 子表漏加清单，这里直接红。MediaItem 自身的三个自引用 FK
    （parent_id / series_id / merged_into_id）走子树级联与合并改指，
    不归本清单，故排除 emby_items 表自身；无 FK 的孤儿行（Transfer*、
    ArtworkOverride 等）不在枚举内，另行评估。
    """
    covered = _covered_child_rows()
    missing = []
    for mapper in em.Base.registry.mappers:
        cls = mapper.class_
        table = cls.__table__
        if table.name == "emby_items":
            continue
        for col in table.columns:
            for fk in col.foreign_keys:
                if fk.column.table.name == "emby_items" \
                        and fk.column.name == "id":
                    if (cls.__name__, col.name) not in covered:
                        missing.append(f"{table.name}.{col.name}")
    assert not missing, (
        "清单漏 FK 子表：%s（新增指向 emby_items 的 FK 子表时只改 "
        "delete_item_child_rows，见其 docstring）" % missing)
