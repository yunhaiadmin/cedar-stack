"""\u540e\u53f0\u4efb\u52a1\u8c03\u5ea6\u95f8\uff1ajanitor \u5468\u671f\u7ef4\u62a4\u7ebf\u7a0b\uff08Go \u8fc1\u79fb\u7b2c 3 \u6b65\u914d\u5957\uff09\u3002

\u95f8\uff08\u9ed8\u8ba4\u5f00\uff1d\u73b0\u884c\u884c\u4e3a\u4e0d\u53d8\uff09\uff1a
- JANITOR_WORKER_IN_SCHEDULER\uff1a\u5173\uff1d\u8c03\u5ea6\u5668\u4e0d\u518d\u62c9\u8d77 Python janitor
  \u5468\u671f\u7ebf\u7a0b\uff08\u5468\u671f\u6e05\u7406\u6539\u7531 Go \u5de5\u4eba\u6309\u540c\u4e00\u53e3\u5f84\u6267\u884c\uff09\uff1b
  \u542f\u52a8\u7ef4\u62a4\uff08run_startup_maintenance\uff0c\u542b\u626b\u63cf\u6536\u5c3e\u4e09\u4ef6\u5957\uff09\u4e0d\u5728\u672c\u95f8
  \u8303\u56f4\u2014\u2014\u5173\u95f8\u65f6\u4ecd\u7167\u5e38\u8dd1\uff0c\u672c\u95f8\u53ea\u505c\u5468\u671f\u7ebf\u7a0b\u3002
\u5de5\u4eba\u672c\u4f53\u903b\u8f91\u4e0d\u5728\u672c\u6587\u4ef6\u8986\u76d6\u8303\u56f4\u3002
"""
from __future__ import annotations

import logging
import os

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import pytest  # noqa: E402

from backend import background_tasks as bt  # noqa: E402
from backend.emby_server import maintenance  # noqa: E402


@pytest.fixture()
def janitor_start(monkeypatch):
    """\u628a maintenance \u4e24\u5165\u53e3\u6362\u6210\u8bb0\u5f55\u5668\u3002"""
    state = {"startup_calls": 0, "start_calls": 0, "result": True}

    def fake_startup_maintenance(*args, **kwargs):
        state["startup_calls"] += 1
        return {}

    def fake_start_janitor(*args, **kwargs):
        state["start_calls"] += 1
        return state["result"]

    monkeypatch.setattr(maintenance, "run_startup_maintenance", fake_startup_maintenance)
    monkeypatch.setattr(maintenance, "start_janitor", fake_start_janitor)
    return state


class TestGateHelper:
    def test_default_on(self, monkeypatch):
        monkeypatch.delenv("JANITOR_WORKER_IN_SCHEDULER", raising=False)
        assert bt.janitor_worker_in_scheduler_enabled() is True

    @pytest.mark.parametrize("raw", ["0", "false", "off", "no"])
    def test_off_values(self, monkeypatch, raw):
        monkeypatch.setenv("JANITOR_WORKER_IN_SCHEDULER", raw)
        assert bt.janitor_worker_in_scheduler_enabled() is False

    @pytest.mark.parametrize("raw", ["1", "true", "on", "yes"])
    def test_on_values(self, monkeypatch, raw):
        monkeypatch.setenv("JANITOR_WORKER_IN_SCHEDULER", raw)
        assert bt.janitor_worker_in_scheduler_enabled() is True


class TestJanitorGate:
    def test_default_starts(self, janitor_start, monkeypatch):
        monkeypatch.delenv("JANITOR_WORKER_IN_SCHEDULER", raising=False)
        assert bt._start_janitor() is True
        assert janitor_start["startup_calls"] == 1
        assert janitor_start["start_calls"] == 1

    def test_gate_off_skips_start_but_keeps_startup_maintenance(
        self, janitor_start, monkeypatch
    ):
        monkeypatch.setenv("JANITOR_WORKER_IN_SCHEDULER", "0")
        assert bt._start_janitor() is False
        assert janitor_start["start_calls"] == 0
        assert janitor_start["startup_calls"] == 1

    def test_gate_on_propagates_result(self, janitor_start, monkeypatch):
        monkeypatch.delenv("JANITOR_WORKER_IN_SCHEDULER", raising=False)
        janitor_start["result"] = False
        assert bt._start_janitor() is False
        assert janitor_start["startup_calls"] == 1
        assert janitor_start["start_calls"] == 1

    def test_gate_off_logs_line(self, janitor_start, monkeypatch, caplog):
        monkeypatch.setenv("JANITOR_WORKER_IN_SCHEDULER", "0")
        with caplog.at_level(logging.INFO, logger="backend.background_tasks"):
            assert bt._start_janitor() is False
        assert "janitor worker \u5df2\u88ab\u8c03\u5ea6\u95f8\u5173\u95ed" in caplog.text
        assert "JANITOR_WORKER_IN_SCHEDULER=0" in caplog.text
