# -*- coding: utf-8 -*-
"""管理后台仪表盘聚合接口。

背景（2026-10-18 面板体检）：面板前端在 AWS 悉尼、后端在美国 VPS，
每次 API 调用固定多约 1 秒跨洋耗时；仪表盘首屏一次扇出多个接口，
最慢一路决定首屏就绪。本接口把各路数据一次返回，前端只跑一趟。
（2026-10-23 新增第 9 路 detail：数据明细 7 表，2026-11-13 货币删除后 6 表，见 get_detail_tables。）

设计口径（与 #1073 同手法）：
- 内部 ThreadPoolExecutor 并行采集，每个采集器持独立 SessionLocal
 （SQLAlchemy Session 不跨线程共享），互不干扰、独立降级。
- 各 part = 原接口响应**原样透传**（字段一字不变）；单个采集失败时
  该 part 为 null（与前端原 soft() 兜底语义一致），不影响其余。
- 进程内整响应 20s TTL 缓存（面板统计类数据容忍秒级陈旧）；
  loader 异常不缓存。
- 老接口一律保留不动，本接口只做聚合。

鉴权：get_current_admin（与 8 个原接口中最严格者一致）。
"""
from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError, as_completed
from datetime import datetime, timedelta
from typing import Any, Callable, Optional

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from backend.api.admin_core import admin_router, get_current_admin
from backend.database import SessionLocal, get_db
from backend.database import cache as _kv_cache
from backend.emby_server.env_util import env_int
from backend import go_biz, models as base_models

logger = logging.getLogger(__name__)

_DASH_TTL_SEC = 20
_DASH_PART_TIMEOUT_SEC = 30
_dash_cache: dict = {}
_dash_lock = threading.Lock()

# (part 名, builder 名)：_collect 在调用时刻用局部 import 解析 builder 名，
# 测试 monkeypatch 目标模块属性时依然生效（与原 lambda 闭包口径一致）。
_JOBS: list[tuple[str, str]] = [
    ("overview", "get_stats_overview"),
    ("playback", "get_playback_stats"),
    ("economy", "economy_stats"),
    ("libraries", "list_libraries"),
    ("servers", "servers_summary"),
    ("realms", "realms_overview"),
    ("backend_services", "get_services_status"),
    ("trend", "get_stats_trend"),
    ("detail", "get_detail_tables"),
    ("ops", "get_ops_snapshot"),
]


def _call_one(
    key: str,
    builder: Callable[..., Any],
    admin_id: int,
    **kwargs: Any,
) -> tuple[str, Any]:
    """单个采集：独立 session + 独立身份，失败返回 None。"""
    db: Optional[Session] = None
    try:
        db = SessionLocal()
        admin = db.query(base_models.WebUser).filter(base_models.WebUser.id == admin_id).first()
        if admin is None:
            raise RuntimeError("admin not found")
        return key, builder(admin, db, **kwargs)
    except Exception as e:  # noqa: BLE001
        logger.warning("仪表盘聚合采集失败 [%s]: %s", key, e)
        return key, None
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass


def _collect(admin_id: int, days: int) -> dict:
    """并行采集 8 个 part，返回 {part: payload|None}。

    单 part 超时（_DASH_PART_TIMEOUT_SEC）：该 part 降级为 None，
    不拖住整个聚合。超时的线程在后台跑完后由 _call_one 的 finally
    关会话，不泄漏（与 admin_tasks.tasks_overview 同手法：手动建池，
    不用 with 的隐式等待——with 会等住 hang 的线程，超时就失去意义）。
    """
    from backend.api.admin import get_playback_stats, get_stats_overview
    from backend.api.admin_economy import economy_stats, get_stats_trend
    from backend.api.admin_services import get_services_status
    from backend.api.realms import realms_overview
    from backend.api.servers import servers_summary
    from backend.emby_server.portal import list_libraries

    # 局部 import 绑定本地名；lambda 在调用时刻解析，测试 monkeypatch 依然生效。
    # trend 的 days 用闭包传入（_JOBS 在模块级，没有 days）。
    builders: dict[str, Callable[[Any, Session], Any]] = {
        "get_stats_overview": lambda a, d: get_stats_overview(a, d),
        "get_playback_stats": lambda a, d: get_playback_stats(a, d),
        "economy_stats": lambda a, d: economy_stats(a, d),
        "list_libraries": lambda a, d: list_libraries(a, d),
        "servers_summary": lambda a, d: servers_summary(a, d),
        "realms_overview": lambda a, d: realms_overview(a, d),
        "get_services_status": lambda a, d: get_services_status(a, d),
        # trend / detail 两路重聚合走定时快照（见下方 #9 段），其余各路现算
        "get_stats_trend": lambda a, d: _snapshot_or_live(
            "trend", days, "get_stats_trend", a, d),
        "get_detail_tables": lambda a, d: _snapshot_or_live(
            "detail", 0, "get_detail_tables", a, d),
        "get_ops_snapshot": lambda a, d: get_ops_snapshot(a, d),
    }
    parts: dict[str, Any] = {}
    ex = ThreadPoolExecutor(max_workers=len(_JOBS), thread_name_prefix="dashagg")
    try:
        futures = {ex.submit(_call_one, key, builders[name], admin_id): key
                   for key, name in _JOBS}
        for fut in as_completed(futures):
            key = futures[fut]
            try:
                _, payload = fut.result(timeout=_DASH_PART_TIMEOUT_SEC)
            except TimeoutError:
                logger.warning("仪表盘聚合采集超时 [%s]（>%ss），已降级为 None",
                               key, _DASH_PART_TIMEOUT_SEC)
                payload = None
            parts[key] = payload
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return parts


def _cached_collect(admin_id: int, days: int) -> dict:
    # 单 flight 锁：20s TTL、管理端低频，查缓存→miss 采集→回填全程串行化，
    # 避免缓存击穿瞬间多请求重复并行采集（8 路 × N 请求）。
    with _dash_lock:
        now = time.monotonic()
        cache_key = f"dash:{days}"
        hit = _dash_cache.get(cache_key)
        if hit and hit[0] > now:
            return hit[1]
        parts = _collect(admin_id, days)
        _dash_cache[cache_key] = (now + _DASH_TTL_SEC, parts)
        return parts


# ==================== 定时快照（FMBY 批一 #9） ====================
# 9 路里最重的两路改读快照，其余不动：
# - trend（get_stats_trend）：5 路查询全是按**原始时间戳** GROUP BY 后
#   拉回 Python 再按日聚合，结果集随事件量涨（90 天窗口可达万级行）；
# - detail（get_detail_tables）：_library_rows 对**全 emby_items 表**
#   做 GROUP BY COUNT/SUM，外加 MovieRequest 全表 GROUP BY——扫的是
#   全系统最大的表。
# 其余各路不适合或没必要快照：playback 有 7 天窗口界、economy/overview
# 是 DB 侧单遍 SUM/COUNT（不回传行）、libraries 带目录可读性与扫描进度
# 等实时状态、backend_services 是心跳——实时性优先，保持现算。
#
# 机制（借鉴 FMBY「读只读提前算好的快照」）：
# - 注册过的 (part, days) 由后台线程按 REFRESH 周期重算，落 CacheManager
#   （Redis 共享，进程重启不丢；记录自带 computed_at 快照时间）；
# - 读路径只读快照：新鲜（<= REFRESH）直接用；陈旧但未过 MAX_STALE
#   先用旧的并触发后台刷新（读不等待）；缺失或过 MAX_STALE 才同步
#   算一次兜底——页面永远不会因为快照缺失而空白；
# - 快照只是同一 builder 结果的落点，payload 与原接口逐字段一致；
#   独立端点（/stats/trend 等）不经这里，行为不变。

_SNAPSHOT_REFRESH_SEC = env_int("DASHBOARD_SNAPSHOT_REFRESH_SEC", 120, 10, 3600)
_SNAPSHOT_MAX_STALE_SEC = env_int("DASHBOARD_SNAPSHOT_MAX_STALE_SEC", 900, 60, 86400)
_SNAP_STORE_PREFIX = "dashsnap"

_snap_registry: dict[str, dict] = {}
_snap_registry_lock = threading.Lock()
_snap_key_locks: dict[str, threading.Lock] = {}
_snap_refreshing: set[str] = set()
_snap_thread_started = False


def _snap_store_key(key: str) -> str:
    return f"{_SNAP_STORE_PREFIX}:{key}"


def _snap_load(key: str) -> Optional[dict]:
    """读快照记录 {computed_at, payload}；缺失/损坏一律 None（回退现算）。"""
    try:
        raw = _kv_cache.get(_snap_store_key(key))
        if not raw:
            return None
        rec = json.loads(raw)
        if not isinstance(rec, dict) or "payload" not in rec:
            return None
        rec["computed_at"] = float(rec.get("computed_at") or 0)
        return rec
    except Exception:  # noqa: BLE001
        return None


def _snap_save(key: str, payload: Any, computed_at: Optional[float] = None) -> None:
    """落快照：记录自带 computed_at；存活时长 = 最大陈旧 + 一个刷新周期，
    过了自然消亡（届时读路径按缺失处理、同步算一次）。"""
    try:
        rec = {"computed_at": computed_at if computed_at is not None else time.time(),
               "payload": payload}
        _kv_cache.set(_snap_store_key(key),
                      json.dumps(rec, ensure_ascii=False),
                      ttl=_SNAPSHOT_MAX_STALE_SEC + _SNAPSHOT_REFRESH_SEC)
    except Exception as e:  # noqa: BLE001
        logger.warning("仪表盘快照 [%s] 落盘失败（不影响本次结果）: %s", key, e)


def _snapshot_builder(builder_name: str, days: int, admin: Any, db: Session) -> Any:
    """按 builder 名现算（与 _collect 同口径的调用时局部 import，
    测试 monkeypatch 目标模块属性依然生效）。"""
    if builder_name == "get_stats_trend":
        from backend.api.admin_economy import get_stats_trend
        return get_stats_trend(days, admin, db)
    return get_detail_tables(admin, db)


def _snap_key_lock(key: str) -> threading.Lock:
    with _snap_registry_lock:
        lock = _snap_key_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _snap_key_locks[key] = lock
        return lock


def _snap_compute(key: str, builder_name: str, days: int, admin: Any,
                  db: Session) -> Any:
    """同步算一次并落快照（per-key 单飞：并发只算一份，其余等锁后读新快照）。"""
    with _snap_key_lock(key):
        rec = _snap_load(key)
        if rec is not None and \
                time.time() - rec["computed_at"] <= _SNAPSHOT_REFRESH_SEC:
            return rec["payload"]
        payload = _snapshot_builder(builder_name, days, admin, db)
        if payload is not None:
            _snap_save(key, payload)
        return payload


def _snap_register(key: str, builder_name: str, days: int, admin_id: int) -> None:
    """把 (part, days) 登记给后台刷新线程（首次登记时顺带把线程拉起来）。"""
    global _snap_thread_started
    start = False
    with _snap_registry_lock:
        _snap_registry[key] = {
            "builder": builder_name, "days": days, "admin_id": admin_id,
        }
        if not _snap_thread_started:
            _snap_thread_started = True
            start = True
    if start:
        threading.Thread(target=_snap_refresher_loop, name="dash-snapshot",
                         daemon=True).start()


def _refresh_snapshot_now(key: str) -> None:
    """同步刷新一条快照：独立 session + 登记时的管理员身份（与 _call_one
    同手法）；失败只告警、保留旧快照。管理员已不存在则注销登记。"""
    with _snap_registry_lock:
        spec = _snap_registry.get(key)
    if spec is None:
        return
    db: Optional[Session] = None
    try:
        db = SessionLocal()
        admin = db.query(base_models.WebUser).filter(
            base_models.WebUser.id == spec["admin_id"]).first()
        if admin is None:
            with _snap_registry_lock:
                _snap_registry.pop(key, None)
            return
        _snap_compute(key, spec["builder"], spec["days"], admin, db)
    except Exception as e:  # noqa: BLE001
        logger.warning("仪表盘快照 [%s] 后台刷新失败，保留旧快照: %s", key, e)
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass


def _snap_schedule_refresh(key: str) -> None:
    """触发一次后台刷新（同 key 单飞：已在刷新就不再起线程）。"""
    with _snap_registry_lock:
        if key in _snap_refreshing or key not in _snap_registry:
            return
        _snap_refreshing.add(key)

    def _run() -> None:
        try:
            _refresh_snapshot_now(key)
        finally:
            with _snap_registry_lock:
                _snap_refreshing.discard(key)

    threading.Thread(target=_run, name="dash-snapshot-one",
                     daemon=True).start()


def _refresh_all_snapshots() -> None:
    """把已过新鲜期的登记快照逐条排上后台刷新（单条失败不影响其余）。"""
    now = time.time()
    with _snap_registry_lock:
        keys = list(_snap_registry)
    for key in keys:
        rec = _snap_load(key)
        if rec is not None and now - rec["computed_at"] < _SNAPSHOT_REFRESH_SEC:
            continue
        _snap_schedule_refresh(key)


def _snap_refresher_loop() -> None:
    while True:
        time.sleep(max(5, _SNAPSHOT_REFRESH_SEC))
        try:
            _refresh_all_snapshots()
        except Exception as e:  # noqa: BLE001
            logger.warning("仪表盘快照刷新轮失败: %s", e)


def _snapshot_or_live(part: str, days: int, builder_name: str, admin: Any,
                      db: Session) -> Any:
    """快照读路径（见上方机制说明）。builder 抛错且有旧快照时先用旧的，
    没有旧快照则原样抛（_call_one 照旧降级为 None）。"""
    key = f"{part}:{days}"
    _snap_register(key, builder_name, days, admin.id)
    rec = _snap_load(key)
    if rec is not None:
        age = time.time() - rec["computed_at"]
        if age <= _SNAPSHOT_REFRESH_SEC:
            return rec["payload"]
        if age <= _SNAPSHOT_MAX_STALE_SEC:
            _snap_schedule_refresh(key)
            return rec["payload"]
    try:
        return _snap_compute(key, builder_name, days, admin, db)
    except Exception:
        if rec is not None:
            logger.warning("仪表盘快照 [%s] 同步重算失败，先用旧快照", key)
            return rec["payload"]
        raise


def _reset_snapshots() -> None:
    """测试用：清登记表与已存快照（后台线程不停，登记为空时它空转）。"""
    with _snap_registry_lock:
        keys = list(_snap_registry)
        _snap_registry.clear()
        _snap_refreshing.clear()
    for key in keys:
        try:
            _kv_cache.delete(_snap_store_key(key))
        except Exception:  # noqa: BLE001
            pass


@admin_router.get("/dashboard/overview")
def dashboard_overview(
    days: int = 14,
    current_admin: base_models.WebUser = Depends(get_current_admin),
    request: Request = None, db: Session = Depends(get_db),
):
    """仪表盘首屏聚合：一次返回 10 路数据。

    - ``days``：趋势图天数（1–90，原 /stats/trend 口径，内部钳制）。
    - ``parts``：各原接口响应的原样映射，采集失败的 part 为 null。
    - 老接口全部保留，本接口失败时前端回退逐个调用。
    """
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, current_admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    days = max(1, min(int(days), 90))
    admin_id = current_admin.id
    parts = _cached_collect(admin_id, days)
    return {
        "success": True,
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "parts": parts,
    }



# ==================== ops part（2026-11-27 仪表盘四块补缺口） ====================
# 第 10 路：老 part 没有的数据一次补齐——有效订阅与 7 天到期、健康
# 一句话、磁盘余量、探测/刮削积压、待处理求片热榜。每个子项独立采集、
# 独立降级（失败只让该子项为 None），不拖垮整个 part。

def _ops_subscriptions(db: Session) -> dict:
    """有效订阅数 + 7 天内到期数。

    口径与 admin_economy.economy_list_subscriptions 的 active/expiring
    筛选逐字一致：status='active' 且 end_date 落在 (now, now+7d]。
    """
    now = datetime.now()
    week_later = now + timedelta(days=7)
    US = base_models.UserSubscription
    active = db.query(US).filter(
        US.status == "active", US.end_date > now).count()
    expiring = db.query(US).filter(
        US.status == "active", US.end_date > now,
        US.end_date <= week_later).count()
    return {"active": int(active), "expiring_7d": int(expiring)}


def _ops_health_disk(db: Session) -> tuple[Optional[dict], Optional[dict]]:
    """健康一句话 + 磁盘余量：复用 observability.snapshot 的探针产物。

    status 只做 level 的映射（ok→healthy、其余→degraded），reasons 取
    warn/down 组件的 message 原文——健康判定不在这里另造。开关未开
    （snapshot enabled=False）时两项都为 None，前端走占位。
    """
    from backend.emby_server import observability

    snap = observability.snapshot(db)
    if not snap.get("enabled"):
        return None, None
    subsystems = snap.get("subsystems") or {}
    reasons = [
        str(s.get("message"))
        for s in subsystems.values()
        if s.get("status") in ("warn", "down") and s.get("message")
    ]
    health = {
        "status": "healthy" if snap.get("level") == "ok" else "degraded",
        "reasons": reasons,
    }
    disk = None
    d = subsystems.get("disk")
    if d is not None:
        free_bytes = None
        try:
            from backend.emby_server import maintenance

            free_bytes = maintenance.resource_report().get("disk_free_bytes")
        except Exception:  # noqa: BLE001
            free_bytes = None
        disk = {
            "free_bytes": free_bytes,
            "free_percent": (d.get("metrics") or {}).get("disk_free_percent"),
            "warn": d.get("status") != "ok",
        }
    return health, disk


def _ops_probe(db: Session) -> dict:
    """探测积压：复用 probe_worker.status_snapshot(light) 的现成字段。"""
    from backend.emby_server import probe_worker

    snap = probe_worker.status_snapshot(db, light=True)
    rt = snap.get("runtime") or {}
    return {
        "pending_ready": int(snap.get("pending_ready") or 0),
        "rate_per_min": rt.get("rate_per_min"),
        "eta_hours": snap.get("eta_hours"),
        "paused": bool(snap.get("paused")),
    }


def _ops_enrich(db: Session) -> dict:
    """刮削积压：pending+enriching 为积压（与 observability._probe_enrich
    的 backlog 同口径）；速率取 enrich_worker.get_progress 的 throughput，
    本进程无完成样本时回退 worker 发布的 Redis 快照（同 _probe_enrich
    通道）。get_progress 自带 session，db 参数只为与其余采集器签名一致。
    """
    from backend.emby_server import enrich_worker

    prog = enrich_worker.get_progress(light=True)
    en = prog.get("enrich") or {}
    pending = int(en.get("pending") or 0) + int(en.get("enriching") or 0)
    tp = prog.get("throughput") or {}
    rate = tp.get("done_per_min") or 0
    if not (tp.get("done_total") or tp.get("retry_total")
            or tp.get("failed_total")):
        try:
            from backend.health_report import _enrich_worker_snapshot

            snap = _enrich_worker_snapshot()
            if snap:
                rate = (snap.get("throughput") or {}).get("done_per_min") or 0
        except Exception:  # noqa: BLE001
            pass
    rate = float(rate) if rate else None
    return {
        "pending_ready": pending,
        "rate_per_min": rate,
        "eta_hours": round(pending / rate / 60.0, 2) if rate else None,
        "paused": not bool(prog.get("enabled", True)),
    }


def _ops_top_requests(db: Session) -> list:
    """待处理求片按作品聚合前 5：有 tmdb_id 按 tmdb 归并（同片不同
    译名合一），无 tmdb 时按片名；title 取组内任一非空片名，取不到
    给占位文案。"""
    from sqlalchemy import func

    rows = (
        db.query(
            base_models.MovieRequest.tmdb_id,
            base_models.MovieRequest.movie_name,
            func.count(base_models.MovieRequest.id),
        )
        .filter(base_models.MovieRequest.status == "pending")
        .group_by(base_models.MovieRequest.tmdb_id,
                  base_models.MovieRequest.movie_name)
        .all()
    )
    merged: dict[str, dict] = {}
    for tmdb_id, name, cnt in rows:
        key = f"tmdb:{tmdb_id}" if tmdb_id else f"name:{name or ''}"
        entry = merged.setdefault(key, {"title": "", "count": 0})
        entry["count"] += int(cnt or 0)
        if not entry["title"] and name:
            entry["title"] = name
    top = sorted(merged.values(), key=lambda e: e["count"], reverse=True)[:5]
    return [
        {"title": e["title"] or "未命名求片", "count": e["count"]}
        for e in top
    ]


def get_ops_snapshot(admin: Any, db: Session) -> dict:
    """ops part 采集器（签名与其它 builder 一致：(admin, db)）。

    子项逐个降级：任一子项抛错只让该子项为 None。
    """
    out: dict[str, Any] = {
        "subscriptions": None,
        "health": None,
        "disk": None,
        "probe": None,
        "enrich": None,
        "top_requests": None,
    }

    def _safe(key: str, fn: Callable[[], Any]) -> None:
        try:
            out[key] = fn()
        except Exception as e:  # noqa: BLE001
            logger.warning("仪表盘 ops 子项 [%s] 采集失败: %s", key, e)
            out[key] = None

    _safe("subscriptions", lambda: _ops_subscriptions(db))
    try:
        out["health"], out["disk"] = _ops_health_disk(db)
    except Exception as e:  # noqa: BLE001
        logger.warning("仪表盘 ops 子项 [health/disk] 采集失败: %s", e)
    _safe("probe", lambda: _ops_probe(db))
    _safe("enrich", lambda: _ops_enrich(db))
    _safe("top_requests", lambda: _ops_top_requests(db))
    return out


# ==================== 数据明细（2026-10-23 用户要求补表） ====================
# 仪表盘原先只有播放排行/热门内容两张表，用户反馈「数据表有点少」。
# 这里一次给齐 6 张明细表（2026-11-13 起；此前 7 张，points_flow 已随货币下线），前端集中在一个「数据明细」区页签切换，
# 不往页面各处铺。全部走既有数据的有界查询（每表 ≤ 14 行），
# 作为聚合接口的第 9 个 part（detail）随 overview 一次返回。

_DETAIL_ROW_LIMIT = 10


def _iso(dt: Any) -> str:
    return dt.isoformat(timespec="seconds") if hasattr(dt, "isoformat") else ""


def get_detail_tables(admin: Any, db: Session) -> dict:
    """6 张仪表盘明细表（见上；points_flow 已随货币于 2026-11-13 下线）。单表查询失败不拖垮其余表：调用方
    (_call_one) 已有整 part 降级；这里对每张表再兜一层，坏表返回空列表。"""
    from datetime import timedelta

    from sqlalchemy import case, func

    from backend import models
    from backend.emby_server import models as em

    out: dict[str, list] = {}

    def _safe(key: str, fn: Callable[[], list]) -> None:
        try:
            out[key] = fn()
        except Exception as e:  # noqa: BLE001
            logger.warning("仪表盘明细表 [%s] 采集失败: %s", key, e)
            out[key] = []

    def _recent_users() -> list:
        rows = (
            db.query(models.WebUser)
            .order_by(models.WebUser.created_at.desc(), models.WebUser.id.desc())
            .limit(_DETAIL_ROW_LIMIT)
            .all()
        )
        return [
            {
                "username": u.username,
                "created_at": _iso(u.created_at),
                "channel": u.register_channel or "",
            }
            for u in rows
        ]

    def _recent_orders() -> list:
        merged: list[dict] = []
        subs = (
            db.query(models.SubscriptionOrder, models.WebUser.username)
            .join(models.WebUser, models.WebUser.id == models.SubscriptionOrder.user_id)
            .order_by(models.SubscriptionOrder.created_at.desc())
            .limit(_DETAIL_ROW_LIMIT)
            .all()
        )
        for o, uname in subs:
            merged.append({
                "username": uname,
                "item": o.item_name or "订阅",
                "kind": "订阅",
                "amount": float(o.amount or 0),
                "status": o.status or "",
                "created_at": _iso(o.created_at),
            })
        merged.sort(key=lambda r: r["created_at"], reverse=True)
        return merged[:_DETAIL_ROW_LIMIT]

    def _library_rows() -> list:
        # 内容统计与刮削进度同出一趟分组查询（ORM 口径：软删除由全局
        # 钩子过滤，合并副本显式排除，与队列口径一致）
        rows = (
            db.query(
                em.MediaItem.library_id,
                em.MediaItem.item_type,
                func.count(em.MediaItem.id),
                func.sum(case(
                    (em.MediaItem.tmdb_id.isnot(None) & (em.MediaItem.tmdb_id != ""), 1),
                    else_=0)),
            )
            .filter(em.MediaItem.merged_into_id.is_(None))
            .group_by(em.MediaItem.library_id, em.MediaItem.item_type)
            .all()
        )
        lib_names = {l.id: l.name for l in db.query(em.Library).all()}
        per_lib: dict[int, dict] = {}
        for lib_id, item_type, cnt, with_tmdb in rows:
            entry = per_lib.setdefault(lib_id, {
                "library": lib_names.get(lib_id, f"库 {lib_id}"),
                "movies": 0, "shows": 0, "episodes": 0, "total": 0,
                "enriched": 0, "pending": 0,
            })
            cnt = int(cnt or 0)
            entry["total"] += cnt
            if item_type == "movie":
                entry["movies"] += cnt
                entry["enriched"] += int(with_tmdb or 0)
            elif item_type == "series":
                entry["shows"] += cnt
                entry["enriched"] += int(with_tmdb or 0)
            elif item_type == "episode":
                entry["episodes"] += cnt
        for entry in per_lib.values():
            entry["pending"] = entry["movies"] + entry["shows"] - entry["enriched"]
        return sorted(per_lib.values(), key=lambda r: r["total"], reverse=True)

    _library_cache: list = []

    def _library_stats() -> list:
        _library_cache.extend(_library_rows())
        return [
            {k: r[k] for k in ("library", "movies", "shows", "episodes", "total")}
            for r in _library_cache
        ]

    def _enrich_progress() -> list:
        rows = _library_cache or _library_rows()
        return [
            {k: r[k] for k in ("library", "enriched", "pending")}
            for r in rows
        ]

    def _seek_hot() -> list:
        rows = (
            db.query(
                models.MovieRequest.movie_name,
                models.MovieRequest.type,
                func.count(models.MovieRequest.id),
                func.sum(case((models.MovieRequest.status == "pending", 1), else_=0)),
            )
            .group_by(models.MovieRequest.movie_name, models.MovieRequest.type)
            .order_by(func.count(models.MovieRequest.id).desc())
            .limit(_DETAIL_ROW_LIMIT)
            .all()
        )
        return [
            {
                "title": name,
                "media_type": mtype or "",
                "count": int(cnt or 0),
                "pending": int(pending or 0),
            }
            for name, mtype, cnt, pending in rows
        ]

    def _activity_days() -> list:
        today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        start = today - timedelta(days=6)
        play_rows = (
            db.query(func.date(em.PlaybackSession.start_time),
                     func.count(em.PlaybackSession.id),
                     func.count(func.distinct(em.PlaybackSession.user_id)))
            .filter(em.PlaybackSession.start_time >= start)
            .group_by(func.date(em.PlaybackSession.start_time))
            .all()
        )
        plays = {str(d): (int(c or 0), int(u or 0)) for d, c, u in play_rows}
        news = {
            str(d): int(c or 0)
            for d, c in db.query(func.date(models.WebUser.created_at),
                                 func.count(models.WebUser.id))
            .filter(models.WebUser.created_at >= start)
            .group_by(func.date(models.WebUser.created_at))
            .all()
        }
        days = []
        for i in range(7):
            day = start + timedelta(days=i)
            key = day.strftime("%Y-%m-%d")
            play_count, active_users = plays.get(key, (0, 0))
            days.append({
                "date": key,
                "active_users": active_users,
                "plays": play_count,
                "new_users": news.get(key, 0),
            })
        return days

    _safe("recent_users", _recent_users)
    _safe("recent_orders", _recent_orders)
    _safe("library_stats", _library_stats)
    _safe("enrich_progress", _enrich_progress)
    _safe("seek_hot", _seek_hot)
    _safe("activity_days", _activity_days)
    return out
