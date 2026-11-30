"""后台任务调度闸：封面每日换组 worker（Go 迁移第 3 步配套）。

闸（默认开＝现行行为不变）：
- COVER_ROTATION_WORKER_IN_SCHEDULER：关＝调度器不再拉起 Python
  封面每日换组调度线程（到点重拼封面改由 Go 工人按同一口径执行）；
  封面每日换组调度本体没有 env 总开关，本闸是调度层唯一停法。
工人本体逻辑不在本文件覆盖范围。
"""
from __future__ import annotations

import os

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import pytest  # noqa: E402

from backend import background_tasks as bt  # noqa: E402
from backend.emby_server import cover_rotation  # noqa: E402


@pytest.fixture()
def rotation_start(monkeypatch):
    """把 cover_rotation.start_cover_rotation_scheduler 换成记录器。"""
    state = {"calls": 0, "result": True}

    def fake_start():
        state["calls"] += 1
        return state["result"]

    monkeypatch.setattr(cover_rotation, "start_cover_rotation_scheduler", fake_start)
    return state


class TestGateHelper:
    def test_default_on(self, monkeypatch):
        monkeypatch.delenv("COVER_ROTATION_WORKER_IN_SCHEDULER", raising=False)
        assert bt.cover_rotation_worker_in_scheduler_enabled() is True

    @pytest.mark.parametrize("raw", ["0", "false", "off", "no"])
    def test_off_values(self, monkeypatch, raw):
        monkeypatch.setenv("COVER_ROTATION_WORKER_IN_SCHEDULER", raw)
        assert bt.cover_rotation_worker_in_scheduler_enabled() is False

    @pytest.mark.parametrize("raw", ["1", "true", "on", "yes"])
    def test_on_values(self, monkeypatch, raw):
        monkeypatch.setenv("COVER_ROTATION_WORKER_IN_SCHEDULER", raw)
        assert bt.cover_rotation_worker_in_scheduler_enabled() is True


class TestCoverRotationGate:
    def test_default_starts(self, rotation_start, monkeypatch):
        monkeypatch.delenv("COVER_ROTATION_WORKER_IN_SCHEDULER", raising=False)
        assert bt._start_cover_rotation() is True
        assert rotation_start["calls"] == 1

    def test_gate_off_skips_start(self, rotation_start, monkeypatch):
        monkeypatch.setenv("COVER_ROTATION_WORKER_IN_SCHEDULER", "0")
        assert bt._start_cover_rotation() is False
        assert rotation_start["calls"] == 0

    def test_gate_on_propagates_result(self, rotation_start, monkeypatch):
        monkeypatch.delenv("COVER_ROTATION_WORKER_IN_SCHEDULER", raising=False)
        rotation_start["result"] = False
        assert bt._start_cover_rotation() is False
        assert rotation_start["calls"] == 1
