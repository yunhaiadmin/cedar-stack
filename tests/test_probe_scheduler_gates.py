"""后台任务调度闸：probe_worker 与变体探活（Go 迁移第 3 步配套）。

闸（默认开＝现行行为不变）：
- PROBE_WORKER_IN_SCHEDULER：关＝调度器不再拉起 Python 常驻探测
  worker（队列改由 Go 工人消费）；总开关 PROBE_ONDEMAND_ENABLED
  保持开——它还管按需探测入队（probe_worker.request_probe）与状态
  口径，不能随常驻工人切换一起关。
- VARIANT_PROBE_IN_SCHEDULER：关＝调度器不再拉起 Python 变体
  探活工人；总开关 VARIANT_AVAILABILITY_PROBE_ENABLED 不动。
两闸相互独立：关一个不连带另一个；工人本体逻辑不在本文件覆盖范围。
"""
from __future__ import annotations

import os

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import pytest  # noqa: E402

from backend import background_tasks as bt  # noqa: E402
from backend.emby_server import probe_worker  # noqa: E402
from backend.emby_server import variant_availability  # noqa: E402


@pytest.fixture()
def probe_start(monkeypatch):
    """把 probe_worker.start 换成记录器，返回 (calls, 结果setter)。"""
    state = {"calls": 0, "result": True}

    def fake_start():
        state["calls"] += 1
        return state["result"]

    monkeypatch.setattr(probe_worker, "start", fake_start)
    return state


@pytest.fixture()
def variant_start(monkeypatch):
    """把 variant_availability.start_probe_worker 换成记录器。"""
    state = {"calls": 0, "result": True, "stop_event": "unset"}

    def fake_start(stop_event=None):
        state["calls"] += 1
        state["stop_event"] = stop_event
        return state["result"]

    monkeypatch.setattr(variant_availability, "start_probe_worker", fake_start)
    return state


class TestGateHelpers:
    def test_defaults_on(self, monkeypatch):
        monkeypatch.delenv("PROBE_WORKER_IN_SCHEDULER", raising=False)
        monkeypatch.delenv("VARIANT_PROBE_IN_SCHEDULER", raising=False)
        assert bt.probe_worker_in_scheduler_enabled() is True
        assert bt.variant_probe_in_scheduler_enabled() is True

    @pytest.mark.parametrize("raw", ["0", "false", "off", "no"])
    def test_off_values(self, monkeypatch, raw):
        monkeypatch.setenv("PROBE_WORKER_IN_SCHEDULER", raw)
        monkeypatch.setenv("VARIANT_PROBE_IN_SCHEDULER", raw)
        assert bt.probe_worker_in_scheduler_enabled() is False
        assert bt.variant_probe_in_scheduler_enabled() is False

    @pytest.mark.parametrize("raw", ["1", "true", "on", "yes"])
    def test_on_values(self, monkeypatch, raw):
        monkeypatch.setenv("PROBE_WORKER_IN_SCHEDULER", raw)
        monkeypatch.setenv("VARIANT_PROBE_IN_SCHEDULER", raw)
        assert bt.probe_worker_in_scheduler_enabled() is True
        assert bt.variant_probe_in_scheduler_enabled() is True


class TestProbeGate:
    def test_default_starts(self, probe_start, monkeypatch):
        monkeypatch.delenv("PROBE_WORKER_IN_SCHEDULER", raising=False)
        assert bt._start_probe() is True
        assert probe_start["calls"] == 1

    def test_gate_off_skips_start(self, probe_start, monkeypatch):
        monkeypatch.setenv("PROBE_WORKER_IN_SCHEDULER", "0")
        assert bt._start_probe() is False
        assert probe_start["calls"] == 0

    def test_gate_on_propagates_result(self, probe_start, monkeypatch):
        monkeypatch.delenv("PROBE_WORKER_IN_SCHEDULER", raising=False)
        probe_start["result"] = False
        assert bt._start_probe() is False
        assert probe_start["calls"] == 1


class TestVariantGate:
    def test_default_starts(self, variant_start, monkeypatch):
        monkeypatch.delenv("VARIANT_PROBE_IN_SCHEDULER", raising=False)
        sentinel = object()
        assert bt._start_variant_availability(sentinel) is True
        assert variant_start["calls"] == 1
        assert variant_start["stop_event"] is sentinel

    def test_gate_off_skips_start(self, variant_start, monkeypatch):
        monkeypatch.setenv("VARIANT_PROBE_IN_SCHEDULER", "0")
        assert bt._start_variant_availability() is False
        assert variant_start["calls"] == 0

    def test_gate_on_propagates_result(self, variant_start, monkeypatch):
        monkeypatch.delenv("VARIANT_PROBE_IN_SCHEDULER", raising=False)
        variant_start["result"] = False
        assert bt._start_variant_availability() is False
        assert variant_start["calls"] == 1


class TestGateIndependence:
    def test_probe_off_variant_still_starts(
            self, probe_start, variant_start, monkeypatch):
        monkeypatch.setenv("PROBE_WORKER_IN_SCHEDULER", "0")
        monkeypatch.delenv("VARIANT_PROBE_IN_SCHEDULER", raising=False)
        assert bt._start_probe() is False
        assert bt._start_variant_availability() is True
        assert probe_start["calls"] == 0
        assert variant_start["calls"] == 1

    def test_variant_off_probe_still_starts(
            self, probe_start, variant_start, monkeypatch):
        monkeypatch.delenv("PROBE_WORKER_IN_SCHEDULER", raising=False)
        monkeypatch.setenv("VARIANT_PROBE_IN_SCHEDULER", "0")
        assert bt._start_probe() is True
        assert bt._start_variant_availability() is False
        assert probe_start["calls"] == 1
        assert variant_start["calls"] == 0
