"""第 7 步第 0 批：Python worker 三条双跑线关停口径。

盘点定案（step7-inventory §3）：enrich_worker、missing_episodes_worker、
seek_fulfill_worker 与 Go 侧双跑，删 Python 前先关停 Python 侧观察
一个业务周期。三条线的关停口径逐条不同：

- seek_fulfill_worker：本体无任何开关，本批新增调度闸
  SEEK_FULFILL_WORKER_IN_SCHEDULER（默认开；关＝调度器不再拉起，
  到货翻状态改由 Go seeksvc 扫描队列收尾钩子按同一口径执行）。
- enrich_worker：已有本体总开关 ENRICH_WORKER=0（start() 入口拦截、
  不拉起任何线程，health_report 同口径），不重复造调度闸——本文件
  只钉住其既有关停行为。
- missing_episodes_worker：已有本体总开关 MISSING_EPISODES_ENABLED=0
  （start() 返回 False 不启动，且每轮热读、运行中关掉整轮让路），
  不重复造调度闸——本文件只钉住其既有关停行为。
"""
from __future__ import annotations

import logging
import os

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import pytest  # noqa: E402

from backend import background_tasks as bt  # noqa: E402
from backend.emby_server import enrich_worker  # noqa: E402
from backend.emby_server import missing_episodes_worker  # noqa: E402
from backend.emby_server import seek_fulfill_worker  # noqa: E402


@pytest.fixture()
def seek_start(monkeypatch):
    """把求片到货盯梢的底层启动入口换成记录器。"""
    state = {"calls": 0, "result": True}

    def fake_start(*args, **kwargs):
        state["calls"] += 1
        return state["result"]

    monkeypatch.setattr(seek_fulfill_worker, "start", fake_start)
    return state


class TestSeekFulfillGateHelper:
    def test_default_on(self, monkeypatch):
        monkeypatch.delenv("SEEK_FULFILL_WORKER_IN_SCHEDULER", raising=False)
        assert bt.seek_fulfill_worker_in_scheduler_enabled() is True

    @pytest.mark.parametrize("raw", ["0", "false", "off", "no"])
    def test_off_values(self, monkeypatch, raw):
        monkeypatch.setenv("SEEK_FULFILL_WORKER_IN_SCHEDULER", raw)
        assert bt.seek_fulfill_worker_in_scheduler_enabled() is False

    @pytest.mark.parametrize("raw", ["1", "true", "on", "yes"])
    def test_on_values(self, monkeypatch, raw):
        monkeypatch.setenv("SEEK_FULFILL_WORKER_IN_SCHEDULER", raw)
        assert bt.seek_fulfill_worker_in_scheduler_enabled() is True


class TestSeekFulfillGate:
    def test_default_starts(self, seek_start, monkeypatch):
        monkeypatch.delenv("SEEK_FULFILL_WORKER_IN_SCHEDULER", raising=False)
        assert bt._start_seek_fulfill() is True
        assert seek_start["calls"] == 1

    def test_gate_off_skips_start(self, seek_start, monkeypatch):
        monkeypatch.setenv("SEEK_FULFILL_WORKER_IN_SCHEDULER", "0")
        assert bt._start_seek_fulfill() is False
        assert seek_start["calls"] == 0

    def test_gate_on_propagates_result(self, seek_start, monkeypatch):
        monkeypatch.delenv("SEEK_FULFILL_WORKER_IN_SCHEDULER", raising=False)
        seek_start["result"] = False
        assert bt._start_seek_fulfill() is False
        assert seek_start["calls"] == 1

    def test_gate_off_logs_line(self, seek_start, monkeypatch, caplog):
        monkeypatch.setenv("SEEK_FULFILL_WORKER_IN_SCHEDULER", "0")
        with caplog.at_level(logging.INFO, logger="backend.background_tasks"):
            assert bt._start_seek_fulfill() is False
        assert "求片到货盯梢 worker 已被调度闸关闭" in caplog.text
        assert "SEEK_FULFILL_WORKER_IN_SCHEDULER=0" in caplog.text


class TestPreexistingGatesPinned:
    """另两条双跑线的既有总开关关停行为（不新造调度闸的依据）。"""

    def test_enrich_existing_switch_blocks_start(self, monkeypatch):
        # ENRICH_ENABLED 是模块级常量（进程启动读一次 env），测试里
        # 直接置假模拟 ENRICH_WORKER=0 的进程。
        monkeypatch.setattr(enrich_worker, "ENRICH_ENABLED", False)
        before = list(enrich_worker._worker_threads)
        assert enrich_worker.start() is None
        assert list(enrich_worker._worker_threads) == before

    def test_enrich_existing_switch_logs_line(self, monkeypatch, caplog):
        monkeypatch.setattr(enrich_worker, "ENRICH_ENABLED", False)
        with caplog.at_level(logging.INFO):
            enrich_worker.start()
        assert "补全 worker 已禁用（ENRICH_WORKER=0）" in caplog.text

    def test_missing_episodes_existing_switch_blocks_start(self, monkeypatch):
        monkeypatch.setenv("MISSING_EPISODES_ENABLED", "0")
        assert missing_episodes_worker.start() is False

    def test_missing_episodes_existing_switch_logs_line(
            self, monkeypatch, caplog):
        monkeypatch.setenv("MISSING_EPISODES_ENABLED", "0")
        with caplog.at_level(logging.INFO):
            assert missing_episodes_worker.start() is False
        assert "缺集核算已禁用（MISSING_EPISODES_ENABLED=0）" in caplog.text
