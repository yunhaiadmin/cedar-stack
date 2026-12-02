# -*- coding: utf-8 -*-
"""P99 修复（L-047）：播放流请求从 API 延迟口径摘出、单独成组。

生产证据：stream.mkv 单请求耗时=整段播放时长（max 102280ms），混在
observability 的 global_p99 里把阈值 2000 的报警口径常年顶 warn，
真 API 慢（Items 搜索）反而被淹没。摘除口径：

1. 流请求（视频流/字幕流）不进 global_p99_ms、不进 api 路由表、
   不进 global_error_ratio；
2. 普通慢 API 请求仍能触发 api 探针的 P99 warn（报警口径不失效）；
3. 流单独成组计数（requests/errors/error_ratio/p99/max＋路由明细），
   totals 全量口径不变（流仍计入总请求数与 playbacks）；
4. request_timing 快照新增 stream 聚合组，routes 路由表原样保留
   （top_routes 可见性不丢）；
5. 分类边界：/emby/stream-ranges、/stream-path-policies/* 是管理
   API 不摘；Videos 家族的非流叶子（Images 等）不摘。
"""
import os

os.environ.setdefault("DATABASE_TYPE", "sqlite")
os.environ.setdefault("REDIS_ENABLED", "false")

import pytest

from backend import request_timing as rt
from backend.emby_server import observability as obs


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    # OBSERVABILITY_ENABLED 按用例期设（monkeypatch）：导入期写 env
    # 会被 test_zz_env_import_hygiene 判违规（收集期污染同进程
    # 其他用例，#1888/#1891 同形态）。observability.enabled() 是
    # 每次调用时读 env，用例期设置即可生效。
    monkeypatch.setenv("OBSERVABILITY_ENABLED", "1")
    obs.reset_metrics()
    rt._reset_for_tests()
    yield
    obs.reset_metrics()
    rt._reset_for_tests()


def test_stream_requests_excluded_from_global_p99():
    for _ in range(99):
        obs.record_request("/emby/Users/1/Items", "GET", 200, 10.0)
    obs.record_request("/emby/Videos/abc123/stream.mkv", "GET", 206, 100_000.0)
    stats = obs.api_stats()
    assert stats["global_p99_ms"] == pytest.approx(10.0)
    assert all("stream" not in r["route"] for r in stats["routes"])


def test_slow_api_request_still_warns():
    for _ in range(100):
        obs.record_request("/emby/Users/1/Items", "GET", 200, 3000.0)
    probe = obs._probe_api()
    assert probe["status"] == "warn"
    assert "P99" in probe["message"]
    assert probe["metrics"]["global_p99_ms"] >= 2000


def test_stream_does_not_trigger_p99_warn():
    for _ in range(50):
        obs.record_request("/emby/Users/1/Items", "GET", 200, 10.0)
    for _ in range(50):
        obs.record_request("/emby/Videos/abc123/stream.mkv", "GET", 206, 60_000.0)
    probe = obs._probe_api()
    assert probe["status"] == "ok"
    assert probe["metrics"]["stream"]["requests"] == 50
    assert probe["metrics"]["stream"]["p99_ms"] == pytest.approx(60_000.0)


def test_stream_group_counts():
    obs.record_request("/emby/Videos/abc/stream.mkv", "GET", 206, 1000.0)
    obs.record_request("/emby/Videos/abc/stream.mkv", "GET", 206, 3000.0)
    obs.record_request("/Videos/abc/stream.mp4", "GET", 200, 2000.0)
    obs.record_request("/emby/Videos/abc/Subtitles/0/Stream.vtt", "GET", 200, 500.0)
    obs.record_request("/emby/Videos/abc/stream.mkv", "GET", 500, 100.0)
    obs.record_request("/api/items", "GET", 200, 10.0)
    stats = obs.api_stats()
    stream = stats["stream"]
    assert stream["requests"] == 5
    assert stream["errors"] == 1
    assert stream["error_ratio"] == pytest.approx(0.2)
    assert stream["max_ms"] == pytest.approx(3000.0)
    # totals 全量口径不变（流仍计入总请求/播放数）
    assert stats["totals"]["requests"] == 6
    assert stats["totals"]["playbacks"] == 5
    # api 侧错误率只算 api 请求：流的 500 不许污染
    assert stats["global_error_ratio"] == 0.0


def test_is_stream_path_boundaries():
    assert obs.is_stream_path("/emby/Videos/x/stream.mkv")
    assert obs.is_stream_path("/Videos/x/stream")
    assert obs.is_stream_path("/emby/videos/x/stream.mp4")
    assert obs.is_stream_path("/emby/Videos/x/Subtitles/1/Stream.srt")
    assert obs.is_stream_path("/emby/Videos/x/ms1/Subtitles/1/123/Stream.srt")
    assert not obs.is_stream_path("/emby/stream-ranges")
    assert not obs.is_stream_path("/stream-path-policies/import")
    assert not obs.is_stream_path("/emby/Videos/x/Images/Primary")
    assert not obs.is_stream_path("/emby/Users/1/Items")
    assert not obs.is_stream_path("/api/play/123")


def test_request_timing_stream_group():
    rt._record("GET", "/emby/Videos/{id}/stream.mkv", 206, 5000.0)
    rt._record("GET", "/emby/Videos/{id}/stream.mkv", 206, 9000.0)
    rt._record("GET", "/emby/Users/{id}/Items", 200, 100.0)
    snap = rt.snapshot()
    # routes 原样：流路由仍在路由表里（top_routes 可见性不丢）
    assert snap["routes"]["GET /emby/Videos/{id}/stream.mkv 206"]["count"] == 2
    grp = snap["stream"]
    assert grp["count"] == 2
    assert grp["total_ms"] == pytest.approx(14000.0)
    assert grp["max_ms"] == pytest.approx(9000.0)
    assert rt.approx_percentile_ms(grp, 0.99) == pytest.approx(9000.0)
