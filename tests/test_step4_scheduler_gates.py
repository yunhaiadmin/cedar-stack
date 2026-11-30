"""后台任务调度闸：第 4 步六件（Go 迁移第 4 步配套）。

闸（默认开＝现行行为不变）：
- SCAN_QUEUE_CONSUMER_IN_SCHEDULER：关＝worker 进程不再消费 Redis
  扫描队列（扫描请求改由 Go 工人消费执行）；API 侧入队桥不在本闸范围。
- STARTUP_SCAN_TAKEOVER_IN_SCHEDULER：关＝启动维护以 scan_owner=False
  跑，扫描收尾三件套（复位残留标志 / 收尾中断流水 / 自动续扫）不接管
  （改由 Go 工人按同一口径执行）；其余启动维护不在本闸范围、照常跑；
  janitor 周期线程闸（JANITOR_WORKER_IN_SCHEDULER）与本闸相互独立。
- AUTO_SCAN_IN_SCHEDULER：关＝调度器不再拉起 Python 定时扫描调度。
- CHASE_NEW_IN_SCHEDULER：关＝调度器不再拉起 Python 追新 watcher。
- FS_WATCHER_IN_SCHEDULER：关＝调度器不再拉起 Python 本机目录实时监听。
- DYNAMIC_LIBRARY_IN_SCHEDULER：关＝调度器不再拉起 Python 动态媒体库
  刷新调度。
工人本体逻辑不在本文件覆盖范围。
"""
from __future__ import annotations

import logging
import os

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import pytest  # noqa: E402

from backend import background_tasks as bt  # noqa: E402
from backend import worker as worker_mod  # noqa: E402
from backend.emby_server import (  # noqa: E402
    auto_scan,
    change_watcher,
    dynamic_library,
    fs_watcher,
    maintenance,
    scan_queue,
)

GATES = [
    ("SCAN_QUEUE_CONSUMER_IN_SCHEDULER", bt.scan_queue_consumer_in_scheduler_enabled),
    ("STARTUP_SCAN_TAKEOVER_IN_SCHEDULER", bt.startup_scan_takeover_in_scheduler_enabled),
    ("AUTO_SCAN_IN_SCHEDULER", bt.auto_scan_in_scheduler_enabled),
    ("CHASE_NEW_IN_SCHEDULER", bt.chase_new_in_scheduler_enabled),
    ("FS_WATCHER_IN_SCHEDULER", bt.fs_watcher_in_scheduler_enabled),
    ("DYNAMIC_LIBRARY_IN_SCHEDULER", bt.dynamic_library_in_scheduler_enabled),
]


class TestGateHelpers:
    @pytest.mark.parametrize("env_name,helper", GATES)
    def test_default_on(self, monkeypatch, env_name, helper):
        monkeypatch.delenv(env_name, raising=False)
        assert helper() is True

    @pytest.mark.parametrize("env_name,helper", GATES)
    @pytest.mark.parametrize("raw", ["0", "false", "off", "no"])
    def test_off_values(self, monkeypatch, env_name, helper, raw):
        monkeypatch.setenv(env_name, raw)
        assert helper() is False

    @pytest.mark.parametrize("env_name,helper", GATES)
    @pytest.mark.parametrize("raw", ["1", "true", "on", "yes"])
    def test_on_values(self, monkeypatch, env_name, helper, raw):
        monkeypatch.setenv(env_name, raw)
        assert helper() is True


@pytest.fixture()
def recorder(monkeypatch):
    """把六件工人入口换成记录器，返回调用计数表。"""
    calls = {"auto_scan": 0, "dynamic_library": 0, "change_watcher": 0,
             "fs_watcher": 0, "scan_queue": 0}
    results = {"auto_scan": True, "dynamic_library": True, "fs_watcher": True}

    def make(name):
        def fake(*args, **kwargs):
            calls[name] += 1
            return results.get(name, True)
        return fake

    monkeypatch.setattr(auto_scan, "start_auto_scan_scheduler", make("auto_scan"))
    monkeypatch.setattr(dynamic_library, "start_dynamic_library_scheduler",
                        make("dynamic_library"))
    monkeypatch.setattr(change_watcher, "start_chase_new_watcher",
                        make("change_watcher"))
    monkeypatch.setattr(fs_watcher, "start_fs_watcher", make("fs_watcher"))
    monkeypatch.setattr(scan_queue, "start_redis_consumer", make("scan_queue"))
    return calls, results


class TestAutoScanGate:
    def test_default_starts(self, recorder, monkeypatch):
        monkeypatch.delenv("AUTO_SCAN_IN_SCHEDULER", raising=False)
        assert bt._start_auto_scan() is True
        assert recorder[0]["auto_scan"] == 1

    def test_gate_off_skips(self, recorder, monkeypatch, caplog):
        monkeypatch.setenv("AUTO_SCAN_IN_SCHEDULER", "0")
        with caplog.at_level(logging.INFO, logger="backend.background_tasks"):
            assert bt._start_auto_scan() is False
        assert recorder[0]["auto_scan"] == 0
        assert "AUTO_SCAN_IN_SCHEDULER=0" in caplog.text


class TestDynamicLibraryGate:
    def test_default_starts(self, recorder, monkeypatch):
        monkeypatch.delenv("DYNAMIC_LIBRARY_IN_SCHEDULER", raising=False)
        assert bt._start_dynamic_library() is True
        assert recorder[0]["dynamic_library"] == 1

    def test_gate_off_skips(self, recorder, monkeypatch, caplog):
        monkeypatch.setenv("DYNAMIC_LIBRARY_IN_SCHEDULER", "0")
        with caplog.at_level(logging.INFO, logger="backend.background_tasks"):
            assert bt._start_dynamic_library() is False
        assert recorder[0]["dynamic_library"] == 0
        assert "DYNAMIC_LIBRARY_IN_SCHEDULER=0" in caplog.text


class TestChangeWatcherGate:
    def test_default_starts(self, recorder, monkeypatch):
        monkeypatch.delenv("CHASE_NEW_IN_SCHEDULER", raising=False)
        assert bt._start_change_watcher() is True
        assert recorder[0]["change_watcher"] == 1

    def test_gate_off_skips(self, recorder, monkeypatch, caplog):
        monkeypatch.setenv("CHASE_NEW_IN_SCHEDULER", "0")
        with caplog.at_level(logging.INFO, logger="backend.background_tasks"):
            assert bt._start_change_watcher() is False
        assert recorder[0]["change_watcher"] == 0
        assert "CHASE_NEW_IN_SCHEDULER=0" in caplog.text


class TestFsWatcherGate:
    def test_default_starts_and_propagates(self, recorder, monkeypatch):
        monkeypatch.delenv("FS_WATCHER_IN_SCHEDULER", raising=False)
        recorder[1]["fs_watcher"] = False
        assert bt._start_fs_watcher() is False
        assert recorder[0]["fs_watcher"] == 1

    def test_gate_off_skips(self, recorder, monkeypatch, caplog):
        monkeypatch.setenv("FS_WATCHER_IN_SCHEDULER", "0")
        with caplog.at_level(logging.INFO, logger="backend.background_tasks"):
            assert bt._start_fs_watcher() is False
        assert recorder[0]["fs_watcher"] == 0
        assert "FS_WATCHER_IN_SCHEDULER=0" in caplog.text


@pytest.fixture()
def startup_recorder(monkeypatch):
    """记录 run_startup_maintenance 收到的 scan_owner 与 janitor 拉起次数。"""
    state = {"scan_owner": None, "startup_calls": 0, "start_calls": 0}

    def fake_startup_maintenance(*args, **kwargs):
        state["startup_calls"] += 1
        state["scan_owner"] = kwargs.get(
            "scan_owner", args[0] if args else True)
        return {}

    def fake_start_janitor(*args, **kwargs):
        state["start_calls"] += 1
        return True

    monkeypatch.setattr(maintenance, "run_startup_maintenance",
                        fake_startup_maintenance)
    monkeypatch.setattr(maintenance, "start_janitor", fake_start_janitor)
    monkeypatch.delenv("JANITOR_WORKER_IN_SCHEDULER", raising=False)
    return state


class TestStartupScanTakeoverGate:
    def test_default_owns_scan_trio(self, startup_recorder, monkeypatch):
        monkeypatch.delenv("STARTUP_SCAN_TAKEOVER_IN_SCHEDULER", raising=False)
        assert bt._start_janitor() is True
        assert startup_recorder["startup_calls"] == 1
        assert startup_recorder["scan_owner"] is True
        assert startup_recorder["start_calls"] == 1

    def test_gate_off_disowns_but_keeps_maintenance_and_janitor(
        self, startup_recorder, monkeypatch, caplog
    ):
        monkeypatch.setenv("STARTUP_SCAN_TAKEOVER_IN_SCHEDULER", "0")
        with caplog.at_level(logging.INFO, logger="backend.background_tasks"):
            assert bt._start_janitor() is True
        assert startup_recorder["startup_calls"] == 1
        assert startup_recorder["scan_owner"] is False
        assert startup_recorder["start_calls"] == 1
        assert "STARTUP_SCAN_TAKEOVER_IN_SCHEDULER=0" in caplog.text


class TestScanQueueConsumerGate:
    def test_default_starts(self, recorder, monkeypatch):
        monkeypatch.delenv("SCAN_QUEUE_CONSUMER_IN_SCHEDULER", raising=False)
        assert worker_mod._start_scan_queue_consumer() is True
        assert recorder[0]["scan_queue"] == 1

    def test_gate_off_skips(self, recorder, monkeypatch, caplog):
        monkeypatch.setenv("SCAN_QUEUE_CONSUMER_IN_SCHEDULER", "0")
        with caplog.at_level(logging.INFO, logger="aetrix-worker"):
            assert worker_mod._start_scan_queue_consumer() is False
        assert recorder[0]["scan_queue"] == 0
        assert "SCAN_QUEUE_CONSUMER_IN_SCHEDULER=0" in caplog.text
