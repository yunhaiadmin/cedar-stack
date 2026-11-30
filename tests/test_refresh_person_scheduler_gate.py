"""后台任务调度闸：人物刷新 worker（Go 迁移第 3 步配套）。

闸（默认开＝现行行为不变）：
- REFRESH_PERSON_WORKER_IN_SCHEDULER：关＝调度器不再拉起 Python
  人物刷新 worker（人物去重/补头像改由 Go 工人按同一口径执行）；
  人物刷新本体没有 env 总开关，本闸是调度层唯一停法。
工人本体逻辑不在本文件覆盖范围。
"""
from __future__ import annotations

import os

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import pytest  # noqa: E402

from backend import background_tasks as bt  # noqa: E402
from backend.emby_server import refresh_person_worker  # noqa: E402


@pytest.fixture()
def person_start(monkeypatch):
    """把 refresh_person_worker.start 换成记录器。"""
    state = {"calls": 0, "result": True}

    def fake_start():
        state["calls"] += 1
        return state["result"]

    monkeypatch.setattr(refresh_person_worker, "start", fake_start)
    return state


class TestGateHelper:
    def test_default_on(self, monkeypatch):
        monkeypatch.delenv("REFRESH_PERSON_WORKER_IN_SCHEDULER", raising=False)
        assert bt.refresh_person_worker_in_scheduler_enabled() is True

    @pytest.mark.parametrize("raw", ["0", "false", "off", "no"])
    def test_off_values(self, monkeypatch, raw):
        monkeypatch.setenv("REFRESH_PERSON_WORKER_IN_SCHEDULER", raw)
        assert bt.refresh_person_worker_in_scheduler_enabled() is False

    @pytest.mark.parametrize("raw", ["1", "true", "on", "yes"])
    def test_on_values(self, monkeypatch, raw):
        monkeypatch.setenv("REFRESH_PERSON_WORKER_IN_SCHEDULER", raw)
        assert bt.refresh_person_worker_in_scheduler_enabled() is True


class TestRefreshPersonGate:
    def test_default_starts(self, person_start, monkeypatch):
        monkeypatch.delenv("REFRESH_PERSON_WORKER_IN_SCHEDULER", raising=False)
        assert bt._start_refresh_person() is True
        assert person_start["calls"] == 1

    def test_gate_off_skips_start(self, person_start, monkeypatch):
        monkeypatch.setenv("REFRESH_PERSON_WORKER_IN_SCHEDULER", "0")
        assert bt._start_refresh_person() is False
        assert person_start["calls"] == 0

    def test_gate_on_propagates_result(self, person_start, monkeypatch):
        monkeypatch.delenv("REFRESH_PERSON_WORKER_IN_SCHEDULER", raising=False)
        person_start["result"] = False
        assert bt._start_refresh_person() is False
        assert person_start["calls"] == 1
