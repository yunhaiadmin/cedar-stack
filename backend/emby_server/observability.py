"""可观测底座：健康探针 + 进程内指标 + 聚合快照（v2.56.0）

## 为什么要做

``/api/health`` 已经能回答「系统好不好」，但回答不了「哪里不好、不好到什么
程度」——probe 队列多深、enrich 卡在哪、SA 配额还剩多少，
全要翻日志或连 DB 查。这是「健康一页」「一键体检」「可观测看板」的前置：
先把各子系统的状态**采集**起来，后面的 UI 才有东西可画。

## 设计原则

1. **只读探针**：所有探针只读 DB/内存状态，**绝不调用 Drive API**
   （用户底线：不触发 Google 风控；探针高频打 API = 自己制造限流）。
2. **不抢主链路**：探针走聚合 COUNT，不做全表扫描；指标是进程内环形缓冲，
   记录一次 = 一次 deque.append + 计数器更新，全程持有**单个全局锁**
   （P3-4，2026-10-12：临界区仅微秒级，默认关闭时零开销；此前文档误写
   "无锁或细粒度锁"，以实现为准）。
3. **开关默认关**：``OBSERVABILITY_ENABLED=1`` 才采集详细指标与探针；
   关闭时聚合接口返回 ``{"enabled": false}``，中间件不记录。
4. **阈值可配置**：所有红黄灯阈值走环境变量，不写死业务数值（铁律：
   只做能力，不做死业务逻辑）。
5. **模块顶层不导入项目内模块**（只用标准库；P3-6，2026-10-12：各探针在函数内
   按需导入 backend.* ——刻意为之，避免循环依赖；此前"不导入任何项目内模块"
   表述不准确），调用方把 db 传进来（参考 scan_progress.py 的做法）。

## 子系统清单

| key        | 探针内容                              | 数据来源（只读）            |
|------------|---------------------------------------|-----------------------------|
| database   | SELECT 1                              | db                          |
| redis      | ping                                  | database.redis_client       |
| disk       | 余量                                  | maintenance.resource_report |
| probe      | 队列深度/速率/失败率/熔断             | probe_worker.status_snapshot|
| enrich     | 积压/速率/失败率                      | DB 聚合 + scan_progress     |
| scan       | 各库扫描状态                          | library_scan_summary        |
| sa_quota   | SA 数量（不打 API）                   | drive_auth.sa_count（文件清单缓存）|
| workers    | 后台线程存活                          | worker_registry.snapshot    |
| api        | P50/P99/错误率（进程内）              | 本模块环形缓冲；
|            | 各路由 p50/p95/均值/最大值（直方图摘要）| backend.request_timing 快照 |
| items_cache| ID 清单缓存命中率                     | items_list_cache.get_stats  |
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections import deque
from typing import Any
from backend.emby_server.env_util import env_float, env_int

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 开关与阈值（全部可配置，默认值只是兜底）
# ---------------------------------------------------------------------------

def enabled() -> bool:
    """总开关，默认关。"""
    return (os.getenv("OBSERVABILITY_ENABLED", "0") or "0").strip().lower() not in {
        "", "0", "false", "no", "off",
    }


# 阈值：warn/dowm 分界（单位见名）
THRESHOLDS = {
    # probe 队列堆积多少条算 warn
    "probe_queue_warn": lambda: env_int("OBS_PROBE_QUEUE_WARN", 1000),
    # enrich 积压多少条算 warn（health_report 的 down 线是 500，这里只做展示分级）
    "enrich_backlog_warn": lambda: env_int("OBS_ENRICH_BACKLOG_WARN", 500),
    # API P99 超过多少毫秒算 warn
    "api_p99_ms_warn": lambda: env_float("OBS_API_P99_MS_WARN", 2000.0),
    # API 错误率超过多少算 warn
    "api_error_ratio_warn": lambda: env_float("OBS_API_ERROR_RATIO_WARN", 0.05),
    # 磁盘余量低于多少算 warn
    "disk_free_warn": lambda: env_float("OBS_DISK_FREE_WARN", 15.0),
}

# ---------------------------------------------------------------------------
# 进程内 API 指标（环形缓冲，中间件调用 record_request）
# ---------------------------------------------------------------------------

# 路由归一化：把 /api/items/123 这类收敛成 /api/items/{id}，避免基数爆炸
def _normalize_path(path: str) -> str:
    parts = path.strip("/").split("/")
    out = []
    for p in parts:
        if p.isdigit():
            out.append("{id}")
        elif len(p) >= 32 and all(c in "0123456789abcdef-" for c in p.lower()):
            out.append("{uuid}")
        else:
            out.append(p)
    return "/" + "/".join(out)


# 登录/播放相关的路径模式（用于分类计数，不写死具体业务；匹配时统一小写）
_LOGIN_PATTERNS = ("/api/auth/login", "/api/login", "/emby/users/authenticate")
_PLAYBACK_PATTERNS = ("/api/play", "/api/stream", "/emby/videos/", "/videos/")

# 播放流分类（P99 修复，2026-12-01，台账 L-047）：流请求的耗时是整段
# 播放/传输时长（生产实测 max 102280ms），不是 API 响应延迟，混进
# global_p99 会把阈值报警口径常年顶 warn、淹没真 API 慢请求。流路由
# 全集 = Videos 家族下以 stream 为文件名的叶子：视频字节流
# （/emby/Videos/{id}/stream[.ext]、/Videos/{id}/stream[.ext]）与字幕
# 流（.../Subtitles/.../Stream.{fmt}，含带 media_source_id 与
# start_ticks 的变体）。只认叶子名：/emby/stream-ranges、
# /stream-path-policies/* 是管理 API、Videos 家族的 Images 等非流
# 叶子都不在此列。流样本单独成组（_LAT_STREAM），可见性不丢。
_STREAM_LEAF_RE = re.compile(r"^stream(\..+)?$")


def is_stream_path(path: str) -> bool:
    """路径是否播放流（视频/字幕流）。大小写不敏感，按段判定。"""
    parts = [p for p in (path or "").lower().split("/") if p]
    if parts and parts[0] == "emby":
        parts = parts[1:]
    if len(parts) < 3 or parts[0] != "videos":
        return False
    return bool(_STREAM_LEAF_RE.match(parts[-1]))


_MAX_SAMPLES = 2000  # 每个路由组最多保留的样本数

_lock = threading.Lock()
# (normalized_path, method) -> deque[(elapsed_ms, status_code, ts)]
_LAT: dict[tuple[str, str], deque] = {}
# 流组样本（与 _LAT 同构，单独成组，不进 global 口径）
_LAT_STREAM: dict[tuple[str, str], deque] = {}
_counters: dict[str, int] = {"requests": 0, "logins": 0, "playbacks": 0, "errors": 0}
# global_error_ratio 的口径计数（P99 修复 L-047）：api 组与流组分开，
# _counters 保持全量口径供 totals 展示不变。
_api_counters: dict[str, int] = {"requests": 0, "errors": 0}
_stream_counters: dict[str, int] = {"requests": 0, "errors": 0}


def record_request(path: str, method: str, status_code: int, elapsed_ms: float) -> None:
    """中间件调用：记录一次请求耗时。关闭时直接返回，零开销。"""
    if not enabled():
        return
    try:
        key = (_normalize_path(path), method.upper())
        now = time.monotonic()
        stream = is_stream_path(path)
        with _lock:
            lat = _LAT_STREAM if stream else _LAT
            dq = lat.get(key)
            if dq is None:
                dq = deque(maxlen=_MAX_SAMPLES)
                lat[key] = dq
            dq.append((elapsed_ms, status_code, now))
            _counters["requests"] += 1
            if status_code >= 500:
                _counters["errors"] += 1
            group = _stream_counters if stream else _api_counters
            group["requests"] += 1
            if status_code >= 500:
                group["errors"] += 1
            lp = path.lower()
            if any(p in lp for p in _LOGIN_PATTERNS):
                _counters["logins"] += 1
            if any(p in lp for p in _PLAYBACK_PATTERNS):
                _counters["playbacks"] += 1
    except Exception:  # noqa: BLE001 — 指标记录永不影响主链路
        pass


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    k = (len(sorted_vals) - 1) * pct
    f = int(k)
    c = min(f + 1, len(sorted_vals) - 1)
    if f == c:
        return sorted_vals[f]
    return sorted_vals[f] + (sorted_vals[c] - sorted_vals[f]) * (k - f)


def _route_rows(items, top_n: int) -> tuple[list[dict], list[float]]:
    """(路由组样本快照) → (按量排序的路由行, 全部样本升序)。"""
    routes = []
    all_samples: list[float] = []
    for (path, method), dq in items:
        samples = [s[0] for s in dq]
        errors = sum(1 for s in dq if s[1] >= 500)
        total = len(dq)
        if not samples:
            continue
        samples.sort()
        all_samples.extend(samples)
        routes.append({
            "route": f"{method} {path}",
            "count": total,
            "p50_ms": round(_percentile(samples, 0.5), 1),
            "p99_ms": round(_percentile(samples, 0.99), 1),
            "max_ms": round(samples[-1], 1),
            "error_ratio": round(errors / total, 4) if total else 0.0,
        })
    routes.sort(key=lambda r: r["count"], reverse=True)
    all_samples.sort()
    return routes[:top_n], all_samples


def api_stats(top_n: int = 20) -> dict[str, Any]:
    """各路由组的 P50/P99/错误率。只统计，不打 API。

    global_* 口径只算 API 组（P99 修复 L-047）：播放流耗时是整段传输
    时长，单独在 stream 组里给计数/错误率/P99/最大值与路由明细，
    totals 仍是全量口径（流计入总请求数），老字段一个不少。
    """
    out: dict[str, Any] = {"routes": [], "totals": {}}
    try:
        with _lock:
            totals = dict(_counters)
            api_counters = dict(_api_counters)
            stream_counters = dict(_stream_counters)
            items = list(_LAT.items())
            stream_items = list(_LAT_STREAM.items())
        routes, all_samples = _route_rows(items, top_n)
        out["routes"] = routes
        out["totals"] = totals
        # 全局 P99（跨 API 路由，用于红黄灯；流组不进）
        out["global_p99_ms"] = round(_percentile(all_samples, 0.99), 1)
        out["global_error_ratio"] = round(
            api_counters["errors"] / api_counters["requests"], 4) \
            if api_counters.get("requests") else 0.0
        stream_routes, stream_samples = _route_rows(stream_items, top_n)
        s_req = stream_counters.get("requests", 0)
        s_err = stream_counters.get("errors", 0)
        out["stream"] = {
            "requests": s_req,
            "errors": s_err,
            "error_ratio": round(s_err / s_req, 4) if s_req else 0.0,
            "p99_ms": round(_percentile(stream_samples, 0.99), 1),
            "max_ms": round(stream_samples[-1], 1) if stream_samples else 0.0,
            "routes": stream_routes,
        }
    except Exception as exc:  # noqa: BLE001
        logger.debug("计算 API 指标失败: %s", exc)
    return out


def reset_metrics() -> None:
    """测试隔离用：清空进程内指标。"""
    with _lock:
        _LAT.clear()
        _LAT_STREAM.clear()
        for k in _counters:
            _counters[k] = 0
        for k in _api_counters:
            _api_counters[k] = 0
        for k in _stream_counters:
            _stream_counters[k] = 0


# ---------------------------------------------------------------------------
# 健康探针（全部只读，不调用 Drive API）
# ---------------------------------------------------------------------------

def _ok(key: str, metrics: dict | None = None, message: str = "") -> dict:
    return {"key": key, "status": "ok", "message": message, "metrics": metrics or {}}


def _warn(key: str, message: str, metrics: dict | None = None) -> dict:
    return {"key": key, "status": "warn", "message": message, "metrics": metrics or {}}


def _down(key: str, message: str, metrics: dict | None = None) -> dict:
    return {"key": key, "status": "down", "message": message, "metrics": metrics or {}}


def _probe_database(db) -> dict:
    try:
        from sqlalchemy import text
        db.execute(text("SELECT 1"))
        return _ok("database", message="数据库连通")
    except Exception as exc:  # noqa: BLE001
        return _down("database", f"数据库不可用：{str(exc)[:120]}")


def _probe_redis() -> dict:
    try:
        from backend import database as dbmod
        r = dbmod.redis_client
        if r is None:
            return _warn("redis", "Redis 未配置（有本地回退）")
        r.ping()
        return _ok("redis", message="Redis 连通")
    except Exception as exc:  # noqa: BLE001
        return _warn("redis", f"Redis 不可用：{str(exc)[:120]}")


def _probe_disk() -> dict:
    try:
        from backend.emby_server import maintenance
        rep = maintenance.resource_report()
        free_pct = rep.get("disk_free_percent")
        m = {"disk_free_percent": free_pct}
        if free_pct is not None and float(free_pct) < THRESHOLDS["disk_free_warn"]():
            return _warn("disk", f"磁盘余量偏低（{float(free_pct):.0f}% 剩余）", m)
        return _ok("disk", m, "磁盘余量正常")
    except Exception as exc:  # noqa: BLE001
        logger.debug("磁盘探针失败: %s", exc)
        return _warn("disk", "磁盘信息读取失败")


def _probe_workers() -> dict:
    try:
        from backend.emby_server import worker_registry as _wr
        workers = _wr.snapshot()
        dead = [n for n, s in workers.items() if not s.get("alive")]
        m = {"total": len(workers), "dead": dead}
        if dead:
            return _warn("workers", f"后台 worker 线程已死亡：{', '.join(dead)}", m)
        return _ok("workers", m, f"{len(workers)} 个 worker 存活")
    except Exception as exc:  # noqa: BLE001
        logger.debug("worker 探针失败: %s", exc)
        return _warn("workers", "worker 状态读取失败")


def _probe_queue(db) -> dict:
    """probe 队列深度/速率/熔断（只读内存+DB，不打 Drive API）。"""
    try:
        from backend.emby_server import probe_worker
        ps = probe_worker.status_snapshot(db)
        rt = ps.get("runtime") or {}
        m = {
            "pending_ready": ps.get("pending_ready", 0),
            "retrying": ps.get("retrying", 0),
            "stale_probing": ps.get("stale_probing", 0),
            "paused": ps.get("paused", False),
            "running": rt.get("running", False),
            "rate_per_min": rt.get("rate_per_min"),
            "eta_hours": ps.get("eta_hours"),
        }
        open_breakers = [k for k, b in (rt.get("breakers") or {}).items()
                         if b.get("open_for_sec")]
        m["open_breakers"] = open_breakers
        if ps.get("enabled") and not ps.get("paused") and ps.get("pending_ready", 0) > 0 \
                and not rt.get("running"):
            return _warn("probe", f"{ps['pending_ready']} 条待探测但 worker 没在跑", m)
        if open_breakers:
            return _warn("probe", f"熔断中的挂载：{'、'.join(open_breakers)}", m)
        if ps.get("pending_ready", 0) >= THRESHOLDS["probe_queue_warn"]():
            return _warn("probe", f"探测队列堆积 {ps['pending_ready']} 条", m)
        return _ok("probe", m, "探测队列正常")
    except Exception as exc:  # noqa: BLE001
        logger.debug("probe 探针失败: %s", exc)
        return _warn("probe", "探测状态读取失败")


def _probe_enrich(db) -> dict:
    """enrich 积压（DB 聚合，只读）。

    P3-5（2026-10-12）时这里与 ``health_report.collect`` 各跑一份相同的
    4 次 enrich_status COUNT，重复是刻意的（设计原则#5：顶层不导入项目
    内模块）。C-02（2026-11-28）：这族聚合已收敛到 ``item_status_counts``
    共享缓存（短 TTL），本探针在函数内懒导入取分布——原则#5 不变（仍不
    在顶层导入），口径不变（见下 r37）。
    r37：与 health_report._enrich_count 同口径——只数真实条目，合并副本
    （merged_into_id 非空）按设计不参与补全，算进来会让积压常年虚高几万条、
    探针长 warn（2026-10-16 实测：真实 pending 2 条、副本 pending 72167 条）。
    """
    try:
        try:
            from backend.emby_server import item_status_counts
            dist = item_status_counts.enrich_status_counts(db)
            counts = {st: int(dist.get(st, 0))
                      for st in ("pending", "enriching", "done", "failed")}
        except Exception:  # noqa: BLE001 — 分布读取失败按全 0（原逐状态口径）
            counts = {"pending": 0, "enriching": 0, "done": 0, "failed": 0}
        backlog = counts["pending"] + counts["enriching"]
        m = {"backlog": backlog, **counts}
        try:
            from backend.emby_server import scan_progress as progress
            tp = progress.throughput()
            m["done_per_min"] = tp.get("done_per_min", 0)
            m["idle_sec"] = tp.get("idle_sec")
            if not (tp.get("done_total") or tp.get("retry_total")
                    or tp.get("failed_total")):
                # 本进程不是 worker（分离部署）：计数恒空，速率/闲置回退
                # worker 发布的 Redis 快照——与 health_report 同一通道、
                # 同一读取口（_probe_scan 引 health_report 同例），否则
                # 面板速率恒 0、system_alerts 的补全停滞告警永远拿不到
                # 真实的 idle_sec（L-009）。
                from backend.health_report import _enrich_worker_snapshot
                snap = _enrich_worker_snapshot()
                if snap:
                    stp = snap.get("throughput") or {}
                    m["done_per_min"] = stp.get("done_per_min", 0)
                    m["worker_last_done_at"] = stp.get("last_done_at")
                    last = stp.get("last_done_at")
                    if last:
                        try:
                            from datetime import datetime as _dt
                            m["idle_sec"] = max(0, int(
                                (_dt.now() - _dt.fromisoformat(str(last)))
                                .total_seconds()))
                        except ValueError:
                            pass
        except Exception:  # noqa: BLE001
            pass
        if backlog >= THRESHOLDS["enrich_backlog_warn"]():
            return _warn("enrich", f"补全队列积压 {backlog} 条", m)
        return _ok("enrich", m, "补全队列正常")
    except Exception as exc:  # noqa: BLE001
        logger.debug("enrich 探针失败: %s", exc)
        return _warn("enrich", "补全状态读取失败")


def _probe_scan(db) -> dict:
    """各库扫描状态（复用 health_report 的汇总，只读）。"""
    try:
        from backend.health_report import library_scan_summary
        s = library_scan_summary(db)
        if s["failed"]:
            names = "、".join(x["name"] for x in s["last_failed"][:3])
            return _warn("scan", f"{s['failed']} 个库扫描失败：{names}", s)
        if s["scanning"]:
            return _ok("scan", s, f"{s['scanning']} 个库正在扫描")
        return _ok("scan", s, "扫描状态正常")
    except Exception as exc:  # noqa: BLE001
        logger.debug("扫描探针失败: %s", exc)
        return _warn("scan", "扫描状态读取失败")


def _probe_sa_quota() -> dict:
    """SA 配额水位：读 SA 文件清单缓存（``_discover_sa_files`` 的 ``_sa_files``
    全局缓存），绝不调用 Drive API 查配额。

    为什么不去查真实配额：Drive API 的配额查询本身消耗配额，探针高频调用
    = 自己制造限流，违反用户「不触发 Google 风控」底线。
    熔断状态由 probe 探针统一报告（避免重复查库），这里只报 SA 数量。
    """
    try:
        from backend.emby_server import drive_auth as _da
        m: dict[str, Any] = {"sa_count": _da.sa_count()}
        if m["sa_count"] == 0:
            return _warn("sa_quota", "未配置 SA 账号", m)
        return _ok("sa_quota", m, f"{m['sa_count']} 个 SA 就绪")
    except Exception as exc:  # noqa: BLE001
        logger.debug("SA 探针失败: %s", exc)
        return _warn("sa_quota", "SA 状态读取失败")


def _request_timing_summary(top_n: int = 10) -> dict:
    """request_timing 直方图的紧凑摘要（R-03，2026-11-28）。

    只取按请求量前 N 的路由，每条给 count/mean_ms/p50_ms/p95_ms/
    max_ms——分位由直方图桶近似算（与 snapshot() 的桶口径一致）。
    完整直方图仍由 backend.request_timing.snapshot() 提供。
    读不到（模块未加载/直方图为空）返回空摘要，绝不影响探针；
    有界：只输出前 N 条，health 响应体不随路由数膨胀。
    """
    try:
        from backend import request_timing as _rt
        snap = _rt.snapshot()
        rows = []
        for key, e in (snap.get("routes") or {}).items():
            cnt = int(e.get("count") or 0)
            if cnt <= 0:
                continue
            rows.append({
                "route": key,
                "count": cnt,
                "mean_ms": round(float(e.get("total_ms") or 0.0) / cnt, 1),
                "p50_ms": _rt.approx_percentile_ms(e, 0.5),
                "p95_ms": _rt.approx_percentile_ms(e, 0.95),
                "max_ms": e.get("max_ms", 0),
            })
        rows.sort(key=lambda r: r["count"], reverse=True)
        sgrp = snap.get("stream") or {}
        s_count = int(sgrp.get("count") or 0)
        return {"started_at": snap.get("started_at"),
                "bucket_bounds_ms": snap.get("bucket_bounds_ms"),
                "total_routes": len(rows),
                "top_routes": rows[:top_n],
                # P99 修复（L-047）：流组聚合（与 routes/top_routes 并存，
                # 路由表原样不摘，流的量级在这里单独看）。
                "stream": {
                    "count": s_count,
                    "p99_ms": _rt.approx_percentile_ms(sgrp, 0.99) if s_count else 0.0,
                    "max_ms": sgrp.get("max_ms", 0),
                }}
    except Exception as exc:  # noqa: BLE001 — 摘要失败不影响探针
        logger.debug("请求耗时摘要读取失败: %s", exc)
        return {"total_routes": 0, "top_routes": []}


def _probe_api() -> dict:
    """API 指标红黄灯（进程内数据，不打 API）。"""
    try:
        stats = api_stats(top_n=5)
        p99 = stats.get("global_p99_ms", 0)
        err = stats.get("global_error_ratio", 0)
        m = {
            "global_p99_ms": p99,
            "global_error_ratio": err,
            "totals": stats.get("totals", {}),
            "top_routes": stats.get("routes", []),
            # P99 修复（L-047）：流组单独成组（计数/错误率/P99/路由明细），
            # 不进 global 口径与本探针的报警判定。
            "stream": stats.get("stream", {}),
            # R-03：后端请求耗时直方图摘要（只加新键，老字段不动）。
            "request_timing": _request_timing_summary(),
        }
        if err >= THRESHOLDS["api_error_ratio_warn"]():
            return _warn("api", f"API 错误率 {err:.1%}", m)
        if p99 >= THRESHOLDS["api_p99_ms_warn"]():
            return _warn("api", f"API P99 延迟 {p99:.0f}ms", m)
        return _ok("api", m, "API 指标正常")
    except Exception as exc:  # noqa: BLE001
        logger.debug("API 探针失败: %s", exc)
        return _warn("api", "API 指标读取失败")


def _probe_items_cache() -> dict:
    """ID 清单缓存命中率（E-P3-2，2026-10-18）。

    只读 items_list_cache 的 Redis 计数器（hit/miss/recompute/put/
    coalesced），不读不写业务数据。计数器读不到按 0（get_stats 已保证）。
    """
    try:
        from backend.emby_server import items_list_cache as ilc
        st = ilc.get_stats()
        hit = st.get("hit", 0) + st.get("coalesced", 0)
        # 口径说明：coalesced 的等待者复用了领头的写入结果、自己没做全量计算，
        # 视为缓存服务。这里展示的是"请求级命中率"，与"首访命中率"
        # hit/(hit+miss) 是两个口径——后者衡量第一次访问的冷启动比例。
        miss = st.get("miss", 0)
        denom = hit + miss
        m = {
            "hit": st.get("hit", 0),
            "coalesced": st.get("coalesced", 0),
            "miss": miss,
            "recompute": st.get("recompute", 0),
            "put": st.get("put", 0),
            "hit_ratio": (hit / denom) if denom else None,
        }
        if not denom:
            return _ok("items_cache", m, "暂无请求（计数器未累计）")
        return _ok("items_cache", m, f"清单缓存命中率 {m['hit_ratio']:.0%}")
    except Exception as exc:  # noqa: BLE001
        logger.debug("items_cache 探针失败: %s", exc)
        return _warn("items_cache", "缓存计数器读取失败")


# 探针注册表：key → 函数（新增子系统只加一行）
_PROBES = [
    ("database", _probe_database),
    ("redis", _probe_redis),
    ("disk", _probe_disk),
    ("workers", _probe_workers),
    ("probe", _probe_queue),
    ("enrich", _probe_enrich),
    ("scan", _probe_scan),
    ("sa_quota", _probe_sa_quota),
    ("api", _probe_api),
    ("items_cache", _probe_items_cache),
]


def probe_subsystems(db) -> dict[str, dict]:
    """跑全部探针，返回 {key: {status, message, metrics}}。单个探针异常不影响其他。"""
    out: dict[str, dict] = {}
    for key, fn in _PROBES:
        try:
            if key == "database":
                out[key] = fn(db)
            elif key in ("probe", "enrich", "scan"):
                out[key] = fn(db)
            else:
                out[key] = fn()
        except Exception as exc:  # noqa: BLE001
            logger.debug("探针 %s 异常: %s", key, exc)
            out[key] = _warn(key, "探针执行异常")
    return out


def snapshot(db) -> dict[str, Any]:
    """聚合快照：开关关时返回 {"enabled": false}；开时返回各子系统状态。"""
    if not enabled():
        return {"enabled": False}
    subsystems = probe_subsystems(db)
    order = {"ok": 0, "warn": 1, "down": 2}
    worst = "ok"
    for s in subsystems.values():
        if order.get(s["status"], 0) > order.get(worst, 0):
            worst = s["status"]
    return {
        "enabled": True,
        "level": worst,
        "subsystems": subsystems,
        "thresholds": {k: fn() for k, fn in THRESHOLDS.items()},
    }
