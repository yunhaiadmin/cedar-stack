"""后台任务调度闸：G10 任务角色切换三条线（灰度接线配套）。

闸（默认开＝现行行为不变）：
- REMINDERS_IN_SCHEDULER：关＝调度器不再拉起 Python 提醒线
  （到期提醒＋券预订清理＋自动续费同一条线，改由 Go biz 任务
  角色按同一口径执行）。
- TG_BOT_POLLER_IN_SCHEDULER：关＝调度器不再拉起 Python TG Bot
  长轮询（改由 Go biz 任务角色接管；offset 两边同存不断档）。
- PLUGINS_HOST_IN_SCHEDULER：关＝调度器不再在本进程装配插件
  宿主（改由 Go biz 任务角色接管）；只管注册表启动线，main.py
  lifespan 的单体装配点不在本闸范围。
三条线本体逻辑不在本文件覆盖范围。
"""
from __future__ import annotations

import logging
import os

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import pytest  # noqa: E402

from backend import background_tasks as bt  # noqa: E402
from backend import reminders  # noqa: E402
from backend.plugins.host import host as plugin_host  # noqa: E402
from backend.tg_bot import scheduler as tg_scheduler  # noqa: E402

GATES = [
    ("REMINDERS_IN_SCHEDULER", bt.reminders_in_scheduler_enabled),
    ("TG_BOT_POLLER_IN_SCHEDULER", bt.tg_bot_poller_in_scheduler_enabled),
    ("PLUGINS_HOST_IN_SCHEDULER", bt.plugins_host_in_scheduler_enabled),
]


@pytest.fixture()
def line_starts(monkeypatch):
    """把三条线的底层启动入口换成记录器。"""
    state = {
        "reminders": {"calls": 0, "result": True},
        "tg_poller": {"calls": 0, "result": True},
        "plugins": {"calls": 0, "start_tasks": None},
    }

    def fake_reminder_start(*args, **kwargs):
        state["reminders"]["calls"] += 1
        return state["reminders"]["result"]

    def fake_tg_start(*args, **kwargs):
        state["tg_poller"]["calls"] += 1
        return state["tg_poller"]["result"]

    def fake_bootstrap(*args, **kwargs):
        state["plugins"]["calls"] += 1
        state["plugins"]["start_tasks"] = kwargs.get("start_tasks")
        return {}

    monkeypatch.setattr(reminders, "start_reminder_scheduler",
                        fake_reminder_start)
    monkeypatch.setattr(tg_scheduler, "start_tg_bot_poller", fake_tg_start)
    monkeypatch.setattr(plugin_host, "bootstrap", fake_bootstrap)
    return state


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


class TestRemindersGate:
    def test_default_starts(self, line_starts, monkeypatch):
        monkeypatch.delenv("REMINDERS_IN_SCHEDULER", raising=False)
        assert bt._start_reminders() is True
        assert line_starts["reminders"]["calls"] == 1

    def test_gate_off_skips_start(self, line_starts, monkeypatch):
        monkeypatch.setenv("REMINDERS_IN_SCHEDULER", "0")
        assert bt._start_reminders() is False
        assert line_starts["reminders"]["calls"] == 0

    def test_gate_on_propagates_result(self, line_starts, monkeypatch):
        monkeypatch.delenv("REMINDERS_IN_SCHEDULER", raising=False)
        line_starts["reminders"]["result"] = False
        assert bt._start_reminders() is False
        assert line_starts["reminders"]["calls"] == 1

    def test_gate_off_logs_line(self, line_starts, monkeypatch, caplog):
        monkeypatch.setenv("REMINDERS_IN_SCHEDULER", "0")
        with caplog.at_level(logging.INFO, logger="backend.background_tasks"):
            assert bt._start_reminders() is False
        assert "订阅到期提醒调度已被调度闸关闭" in caplog.text
        assert "REMINDERS_IN_SCHEDULER=0" in caplog.text


class TestTgPollerGate:
    def test_default_starts(self, line_starts, monkeypatch):
        monkeypatch.delenv("TG_BOT_POLLER_IN_SCHEDULER", raising=False)
        assert bt._start_tg_poller() is True
        assert line_starts["tg_poller"]["calls"] == 1

    def test_gate_off_skips_start(self, line_starts, monkeypatch):
        monkeypatch.setenv("TG_BOT_POLLER_IN_SCHEDULER", "0")
        assert bt._start_tg_poller() is False
        assert line_starts["tg_poller"]["calls"] == 0

    def test_gate_on_propagates_result(self, line_starts, monkeypatch):
        monkeypatch.delenv("TG_BOT_POLLER_IN_SCHEDULER", raising=False)
        line_starts["tg_poller"]["result"] = False
        assert bt._start_tg_poller() is False
        assert line_starts["tg_poller"]["calls"] == 1

    def test_gate_off_logs_line(self, line_starts, monkeypatch, caplog):
        monkeypatch.setenv("TG_BOT_POLLER_IN_SCHEDULER", "0")
        with caplog.at_level(logging.INFO, logger="backend.background_tasks"):
            assert bt._start_tg_poller() is False
        assert "TG Bot 轮询器已被调度闸关闭" in caplog.text
        assert "TG_BOT_POLLER_IN_SCHEDULER=0" in caplog.text


class TestPluginsHostGate:
    def test_default_starts(self, line_starts, monkeypatch):
        monkeypatch.delenv("PLUGINS_HOST_IN_SCHEDULER", raising=False)
        assert bt._start_plugins() is True
        assert line_starts["plugins"]["calls"] == 1
        assert line_starts["plugins"]["start_tasks"] is True

    def test_gate_off_skips_bootstrap(self, line_starts, monkeypatch):
        monkeypatch.setenv("PLUGINS_HOST_IN_SCHEDULER", "0")
        assert bt._start_plugins() is False
        assert line_starts["plugins"]["calls"] == 0

    def test_gate_off_logs_line(self, line_starts, monkeypatch, caplog):
        monkeypatch.setenv("PLUGINS_HOST_IN_SCHEDULER", "0")
        with caplog.at_level(logging.INFO, logger="backend.background_tasks"):
            assert bt._start_plugins() is False
        assert "插件宿主已被调度闸关闭" in caplog.text
        assert "PLUGINS_HOST_IN_SCHEDULER=0" in caplog.text


class TestGateIsolation:
    """关一条闸只停一条线：同进程其余两条线照常被拉起。"""

    def test_reminders_off_others_start(self, line_starts, monkeypatch):
        monkeypatch.setenv("REMINDERS_IN_SCHEDULER", "0")
        monkeypatch.delenv("TG_BOT_POLLER_IN_SCHEDULER", raising=False)
        monkeypatch.delenv("PLUGINS_HOST_IN_SCHEDULER", raising=False)
        assert bt._start_reminders() is False
        assert bt._start_tg_poller() is True
        assert bt._start_plugins() is True
        assert line_starts["reminders"]["calls"] == 0
        assert line_starts["tg_poller"]["calls"] == 1
        assert line_starts["plugins"]["calls"] == 1

    def test_tg_off_others_start(self, line_starts, monkeypatch):
        monkeypatch.setenv("TG_BOT_POLLER_IN_SCHEDULER", "0")
        monkeypatch.delenv("REMINDERS_IN_SCHEDULER", raising=False)
        monkeypatch.delenv("PLUGINS_HOST_IN_SCHEDULER", raising=False)
        assert bt._start_tg_poller() is False
        assert bt._start_reminders() is True
        assert bt._start_plugins() is True
        assert line_starts["tg_poller"]["calls"] == 0
        assert line_starts["reminders"]["calls"] == 1
        assert line_starts["plugins"]["calls"] == 1

    def test_plugins_off_others_start(self, line_starts, monkeypatch):
        monkeypatch.setenv("PLUGINS_HOST_IN_SCHEDULER", "0")
        monkeypatch.delenv("REMINDERS_IN_SCHEDULER", raising=False)
        monkeypatch.delenv("TG_BOT_POLLER_IN_SCHEDULER", raising=False)
        assert bt._start_plugins() is False
        assert bt._start_reminders() is True
        assert bt._start_tg_poller() is True
        assert line_starts["plugins"]["calls"] == 0
        assert line_starts["reminders"]["calls"] == 1
        assert line_starts["tg_poller"]["calls"] == 1
