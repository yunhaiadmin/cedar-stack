"""维护周期：janitor 两钩子独立 env 闸（Go 迁移第 3 步配套，workers-spec §6）。

闸（默认开＝现行行为不变）：
- ``EMBY_THUMB_BACKFILL_IN_JANITOR``：关＝janitor 不再跑缩略图补生成。
- ``EMBY_IMAGE_WEBP_BACKFILL_IN_JANITOR``：关＝janitor 不再跑存量转 WebP，
  但 ``EMBY_IMAGE_WEBP_BACKFILL`` 总开关保持开（状态接口照常读）。
两闸相互独立：关一个不连带另一个；手动触发（管理后台 POST）不走 janitor、
不受闸影响（不在本文件覆盖范围）。
"""
from __future__ import annotations

import os

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from backend import database as _database  # noqa: E402
from backend import models as _core_models  # noqa: E402,F401 — 注册共享 Base 全部表
from backend.emby_server import foreground_activity as fa  # noqa: E402
from backend.emby_server import image_store  # noqa: E402
from backend.emby_server import maintenance as maint  # noqa: E402
from backend.emby_server import models as em  # noqa: E402


@pytest.fixture()
def mem_db(monkeypatch):
    engine = create_engine("sqlite://")
    em.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    # janitor_tick 在函数内 from backend.database import SessionLocal
    monkeypatch.setattr(_database, "SessionLocal", Session)
    try:
        yield Session
    finally:
        engine.dispose()
        fa.reset_for_tests()


@pytest.fixture()
def hooks(monkeypatch):
    """把两钩子换成记录器，返回调用计数 dict。"""
    calls = {"thumb": 0, "webp": 0}

    def fake_thumb(db, **kw):
        calls["thumb"] += 1
        return {"generated": 0, "done": True, "last_id": 0}

    def fake_webp(db, **kw):
        calls["webp"] += 1
        return {"converted": 0, "done": True, "last_id": 0}

    monkeypatch.setattr(image_store, "backfill_thumbnails", fake_thumb)
    monkeypatch.setattr(image_store, "backfill_webp", fake_webp)
    fa.reset_for_tests()
    return calls


class TestGateHelpers:
    def test_defaults_on(self, monkeypatch):
        monkeypatch.delenv("EMBY_THUMB_BACKFILL_IN_JANITOR", raising=False)
        monkeypatch.delenv("EMBY_IMAGE_WEBP_BACKFILL_IN_JANITOR", raising=False)
        assert image_store.thumb_backfill_in_janitor_enabled() is True
        assert image_store.webp_backfill_in_janitor_enabled() is True

    @pytest.mark.parametrize("raw", ["0", "false", "off", "no"])
    def test_off_values(self, monkeypatch, raw):
        monkeypatch.setenv("EMBY_THUMB_BACKFILL_IN_JANITOR", raw)
        monkeypatch.setenv("EMBY_IMAGE_WEBP_BACKFILL_IN_JANITOR", raw)
        assert image_store.thumb_backfill_in_janitor_enabled() is False
        assert image_store.webp_backfill_in_janitor_enabled() is False


class TestThumbGate:
    def test_default_runs(self, mem_db, hooks, monkeypatch):
        monkeypatch.delenv("EMBY_THUMB_BACKFILL_IN_JANITOR", raising=False)
        maint.janitor_tick()
        assert hooks["thumb"] == 1, "闸默认开时缩略图补生成必须照常跑"

    def test_gate_off_skips_thumb_but_not_webp(self, mem_db, hooks, monkeypatch):
        monkeypatch.setenv("EMBY_THUMB_BACKFILL_IN_JANITOR", "0")
        monkeypatch.setenv("EMBY_IMAGE_WEBP_BACKFILL", "1")
        monkeypatch.delenv("EMBY_IMAGE_WEBP_BACKFILL_IN_JANITOR", raising=False)
        maint.janitor_tick()
        assert hooks["thumb"] == 0, "缩略图闸关时 janitor 不得跑补生成"
        assert hooks["webp"] == 1, "关缩略图闸不连带 WebP（两闸独立）"


class TestWebpGate:
    def test_default_runs(self, mem_db, hooks, monkeypatch):
        monkeypatch.setenv("EMBY_IMAGE_WEBP_BACKFILL", "1")
        monkeypatch.delenv("EMBY_IMAGE_WEBP_BACKFILL_IN_JANITOR", raising=False)
        maint.janitor_tick()
        assert hooks["webp"] == 1, "闸默认开时存量转 WebP 必须照常跑"

    def test_gate_off_skips_webp_but_not_thumb(self, mem_db, hooks, monkeypatch):
        monkeypatch.setenv("EMBY_IMAGE_WEBP_BACKFILL", "1")
        monkeypatch.setenv("EMBY_IMAGE_WEBP_BACKFILL_IN_JANITOR", "0")
        monkeypatch.delenv("EMBY_THUMB_BACKFILL_IN_JANITOR", raising=False)
        maint.janitor_tick()
        assert hooks["webp"] == 0, "WebP 闸关时 janitor 不得跑存量转换"
        assert hooks["thumb"] == 1, "关 WebP 闸不连带缩略图（两闸独立）"
        # 总开关本身不受 janitor 闸影响：状态接口仍读到「开」
        assert image_store.webp_backfill_enabled() is True
