"""后台任务调度闸：截图补剧照 worker（Go 迁移第 3 步配套）。

闸（默认开＝现行行为不变）：
- EPISODE_STILL_WORKER_IN_SCHEDULER：关＝调度器不再拉起 Python
  截图补剧照 worker（缺剧照剧集改由 Go 工人按同一口径补图）；
  总开关 episode_still_enabled 不动（Go 工人侧同名再查一层）。
工人本体逻辑不在本文件覆盖范围。
"""
from __future__ import annotations

import os

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import pytest  # noqa: E402

from backend import background_tasks as bt  # noqa: E402
from backend.emby_server import episode_still_worker  # noqa: E402


@pytest.fixture()
def still_start(monkeypatch):
    """把 episode_still_worker.start 换成记录器。"""
    state = {"calls": 0, "result": True}

    def fake_start():
        state["calls"] += 1
        return state["result"]

    monkeypatch.setattr(episode_still_worker, "start", fake_start)
    return state


class TestGateHelper:
    def test_default_on(self, monkeypatch):
        monkeypatch.delenv("EPISODE_STILL_WORKER_IN_SCHEDULER", raising=False)
        assert bt.episode_still_worker_in_scheduler_enabled() is True

    @pytest.mark.parametrize("raw", ["0", "false", "off", "no"])
    def test_off_values(self, monkeypatch, raw):
        monkeypatch.setenv("EPISODE_STILL_WORKER_IN_SCHEDULER", raw)
        assert bt.episode_still_worker_in_scheduler_enabled() is False

    @pytest.mark.parametrize("raw", ["1", "true", "on", "yes"])
    def test_on_values(self, monkeypatch, raw):
        monkeypatch.setenv("EPISODE_STILL_WORKER_IN_SCHEDULER", raw)
        assert bt.episode_still_worker_in_scheduler_enabled() is True


class TestEpisodeStillGate:
    def test_default_starts(self, still_start, monkeypatch):
        monkeypatch.delenv("EPISODE_STILL_WORKER_IN_SCHEDULER", raising=False)
        assert bt._start_episode_still() is True
        assert still_start["calls"] == 1

    def test_gate_off_skips_start(self, still_start, monkeypatch):
        monkeypatch.setenv("EPISODE_STILL_WORKER_IN_SCHEDULER", "0")
        assert bt._start_episode_still() is False
        assert still_start["calls"] == 0

    def test_gate_on_propagates_result(self, still_start, monkeypatch):
        monkeypatch.delenv("EPISODE_STILL_WORKER_IN_SCHEDULER", raising=False)
        still_start["result"] = False
        assert bt._start_episode_still() is False
        assert still_start["calls"] == 1
