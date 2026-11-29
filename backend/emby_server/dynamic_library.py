"""动态媒体库（NovaEmby 借鉴①，2026-11-28 立项）。

给 ``emby_libraries`` 增加第四种形态 ``kind='dynamic'``：管理员配一套
规则（外部榜单 + 本地条件），后台按计划把命中的**现有条目**物化成一份
带顺序的成员快照（``emby_dynamic_library_items``，带 generation 换代）。
客户端眼里它就是一个普通媒体库——条目本体、权限、观看记录全部沿用原
条目（/Items 分支按成员表过滤、之后照旧过 library_scope 原库权限）。

设计要点（设计稿 goals/novaemby-2/hidden_files/design-1-dynamic-library.md）：

- 规则只存管理员可配的能力参数（榜单源/条件/排序/上限/刷新计划），
  不写死任何具体榜单名、分类名、演员名（产品铁律）。
- 原子换代：新一代成员整批插入后才删旧代，单事务提交；刷新失败
  （外部源异常、榜单为空、最终成员为 0）一律保留上次成员，只记
  ``last_refresh_status='failed'`` + 错误摘要，管理端标红、用户端无感。
- 发行来源 / 分辨率口径：``emby_items.media_source`` /
  ``video_resolution`` 两列在现行代码里没有写入口（生产全 NULL），
  正式口径是 DTO 层现行做法——从文件名派生（``filename_meta``，
  见 api.py 条目 DTO）。本引擎同口径：计算时对候选条目的
  ``file_path`` basename 做 ``parse_filename``；REMUX 在解析器里被
  归进 BluRay，这里额外按 token 单列一个可选值（选 REMUX 只认名字
  里带 remux 的文件，选 BluRay 时 REMUX 文件按解析器口径同样命中）。
  剧集行没有 file_path，这两个条件对剧集天然不命中（只影响电影）。
- 调度仿 ``auto_scan``：daemon 线程每 60 秒 tick，worker 与面板
  （非 api 角色）双入口启动、进程内防重。刷新占用以 ``next_refresh_at``
  作租约（claim 时推后 30 分钟），进程崩溃后租约到期自动可再刷。
- 总开关 env ``ENABLE_DYNAMIC_LIBRARIES``（默认开）：关时 Views 不出、
  /Items 直达 404、调度不跑——出问题一键摘除（仿虚拟库先例）。
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from datetime import datetime, timedelta

from sqlalchemy import or_

from backend.database import SessionLocal
from backend.emby_server import facets, identity_gate
from backend.emby_server import models as em
from backend.emby_server import tmdb as tmdb_mod
from backend.emby_server.filename_meta import parse_filename

logger = logging.getLogger(__name__)

KIND_DYNAMIC = "dynamic"
HARD_LIMIT = 1000          # 成员硬顶（防误配爆表）
DEFAULT_LIMIT = 50
DEFAULT_REFRESH_TIME = "04:30"
CLAIM_LEASE_MINUTES = 30   # 刷新占用租约：进程崩溃后最长 30 分钟可被接管
CHECK_INTERVAL = 60        # 调度 tick 秒数（与 auto_scan 同）
MAX_LIBS_PER_TICK = 20     # 单轮 tick 最多刷新几个库（串行、有界）

CONTENT_TYPES = ("movie", "series")
MEDIA_KINDS = ("movie", "tv", "all")
SORTS = ("chart", "rating", "year_desc", "date_added_desc", "name")
REFRESH_MODES = ("manual", "hourly", "daily", "weekly")
# 发行来源可选值：前五个与 filename_meta 解析器规范名一致，REMUX 为
# 本引擎按文件名单列的附加值（见模块 docstring）。
MEDIA_SOURCE_VALUES = ["WEB-DL", "BluRay", "WEBRip", "HDTV", "DVDRip", "REMUX"]
RESOLUTION_VALUES = ["2160p", "1080p", "720p", "480p"]

_REMUX_RE = re.compile(r"remux", re.IGNORECASE)
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def dynamic_libraries_enabled() -> bool:
    """总开关（env，默认开）：与虚拟库 ``_virtual_libraries_enabled`` 同口径。"""
    return os.getenv("ENABLE_DYNAMIC_LIBRARIES", "true").strip().lower() not in (
        "0", "false", "no")


# ---------------------------------------------------------------------------
# 榜单源注册表（代码注册、数据驱动渲染：新增源只加一条 + 一个 fetch 分支）
# ---------------------------------------------------------------------------

def chart_sources() -> list[dict]:
    """榜单源注册表：id / 名称 / 是否可用 / 参数定义。

    可用性在这里集中判定：TMDB 三榜只依赖既有 TMDB key 池；
    MDBList 二期接入（一期置灰，原因随下发给表单展示）。
    """
    tmdb_ok = bool(getattr(tmdb_mod.tmdb_client, "configured", False))
    tmdb_reason = None if tmdb_ok else "未配置 TMDB API Key"
    return [
        {"id": "tmdb_trending", "name": "TMDB 趋势", "available": tmdb_ok,
         "reason": tmdb_reason, "media_kinds": ["movie", "tv", "all"],
         "windows": ["day", "week"]},
        {"id": "tmdb_popular", "name": "TMDB 热门", "available": tmdb_ok,
         "reason": tmdb_reason, "media_kinds": ["movie", "tv", "all"],
         "windows": []},
        {"id": "tmdb_top_rated", "name": "TMDB 高分", "available": tmdb_ok,
         "reason": tmdb_reason, "media_kinds": ["movie", "tv", "all"],
         "windows": []},
        {"id": "mdblist", "name": "MDBList 榜单（烂番茄等）", "available": False,
         "reason": "二期接入（需管理员配置 MDBList API Key）",
         "media_kinds": ["movie", "tv", "all"], "windows": []},
    ]


def _chart_source(source_id: str) -> dict | None:
    for src in chart_sources():
        if src["id"] == source_id:
            return src
    return None


class ChartError(Exception):
    """榜单拉取失败（外部源异常/未配置/返回空）：刷新按失败处理、保留旧成员。"""


def _fetch_chart_page(source_id: str, media_kind: str, window: str,
                      page: int) -> list[dict]:
    """拉一页榜单原始 results；失败抛 ChartError。"""
    client = tmdb_mod.tmdb_client
    if not getattr(client, "configured", False):
        raise ChartError("TMDB 未配置 API Key，榜单不可用")
    try:
        if source_id == "tmdb_trending":
            data = client.trending(media_kind, window or "week", page)
        elif source_id == "tmdb_popular":
            data = client.popular(media_kind, page)
        elif source_id == "tmdb_top_rated":
            data = client.top_rated(media_kind, page)
        else:
            raise ChartError(f"榜单源未接入：{source_id}")
    except ChartError:
        raise
    except Exception as exc:  # noqa: BLE001 — TMDB 瞬态异常统一转 ChartError
        raise ChartError(f"榜单请求失败：{exc}") from exc
    if not data or not isinstance(data.get("results"), list):
        raise ChartError("榜单返回为空")
    return data["results"]


def fetch_chart_entries(chart: dict) -> list[tuple[str, str]]:
    """按规则拉满 chart.pages 页，返回有序 [(tmdb_id, 'movie'|'tv'), …]。

    media_kind='all' 且源是 popular/top_rated（TMDB 无 all 端点）时
    movie/tv 各拉一份、按名次交错合并。trending 有原生 all 端点。
    """
    source_id = chart["source"]
    media_kind = chart.get("media_kind") or "all"
    window = chart.get("window") or "week"
    pages = max(1, min(int(chart.get("pages") or 2), 5))
    entries: list[tuple[str, str]] = []

    def _collect(kind: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        for page in range(1, pages + 1):
            for hit in _fetch_chart_page(source_id, kind, window, page):
                tmdb_id = hit.get("id")
                if tmdb_id is None:
                    continue
                mt = hit.get("media_type") or kind
                if mt not in ("movie", "tv"):
                    continue
                out.append((str(tmdb_id), mt))
        return out

    if media_kind in ("movie", "tv"):
        entries = _collect(media_kind)
    elif source_id == "tmdb_trending":
        entries = _collect("all")
    else:
        movies = _collect("movie")
        shows = _collect("tv")
        for i in range(max(len(movies), len(shows))):
            if i < len(movies):
                entries.append(movies[i])
            if i < len(shows):
                entries.append(shows[i])
    # 同一 id 在多页/交错里重复出现时只留第一次（榜单序以首次为准）
    seen: set[tuple[str, str]] = set()
    deduped: list[tuple[str, str]] = []
    for entry in entries:
        if entry not in seen:
            seen.add(entry)
            deduped.append(entry)
    if not deduped:
        raise ChartError("榜单返回为空")
    return deduped


# ---------------------------------------------------------------------------
# 规则规范化（保存/预览的唯一入口：非法规则在这里挡下，不许落库）
# ---------------------------------------------------------------------------

def normalize_rule(raw) -> dict:
    """把管理员提交的规则 dict 规范化为引擎口径；非法抛 ValueError（中文）。"""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ValueError("规则必须是对象")
    raw_types = raw.get("content_types")
    if raw_types is None:
        raw_types = list(CONTENT_TYPES)
    content_types = [t for t in raw_types if t in CONTENT_TYPES]
    if not content_types:
        raise ValueError("至少选择一种内容类型（电影 / 剧集）")
    source_library_ids = []
    for v in raw.get("source_library_ids") or []:
        try:
            source_library_ids.append(int(v))
        except (TypeError, ValueError):
            raise ValueError("来源库 id 非法") from None

    chart = raw.get("chart")
    if chart is not None:
        if not isinstance(chart, dict):
            raise ValueError("榜单配置必须是对象")
        src = _chart_source(str(chart.get("source") or ""))
        if src is None:
            raise ValueError(f"未知榜单源：{chart.get('source')}")
        if not src["available"]:
            raise ValueError(f"榜单源暂不可用：{src['reason'] or src['name']}")
        media_kind = str(chart.get("media_kind") or "all")
        if media_kind not in MEDIA_KINDS:
            raise ValueError("榜单类型只能是 movie / tv / all")
        window = chart.get("window")
        if src["windows"]:
            window = str(window or "week")
            if window not in src["windows"]:
                raise ValueError(f"榜单窗口只能是 {' / '.join(src['windows'])}")
        else:
            window = None
        try:
            pages = int(chart.get("pages") or 2)
        except (TypeError, ValueError):
            raise ValueError("榜单页数非法") from None
        chart = {"source": src["id"], "media_kind": media_kind,
                 "window": window, "pages": max(1, min(pages, 5))}

    filters_in = raw.get("filters") or {}
    if not isinstance(filters_in, dict):
        raise ValueError("筛选条件必须是对象")

    def _int_or_none(key):
        v = filters_in.get(key)
        if v is None or v == "":
            return None
        try:
            return int(v)
        except (TypeError, ValueError):
            raise ValueError(f"{key} 必须是整数") from None

    rating_min = filters_in.get("rating_min")
    if rating_min is not None and rating_min != "":
        try:
            rating_min = float(rating_min)
        except (TypeError, ValueError):
            raise ValueError("评分下限必须是数字") from None
        if not (0 < rating_min <= 10):
            raise ValueError("评分下限需在 0~10 之间")
    else:
        rating_min = None

    media_sources = [s for s in (filters_in.get("media_sources") or [])
                     if s in MEDIA_SOURCE_VALUES]
    resolutions = [s for s in (filters_in.get("resolutions") or [])
                   if s in RESOLUTION_VALUES]
    filters = {
        "genres": [str(g).strip() for g in (filters_in.get("genres") or [])
                   if str(g).strip()],
        "year_min": _int_or_none("year_min"),
        "year_max": _int_or_none("year_max"),
        "rating_min": rating_min,
        "person_tmdb_id": (str(filters_in.get("person_tmdb_id")).strip()
                           if filters_in.get("person_tmdb_id") else None),
        "person_name": (str(filters_in.get("person_name")).strip()
                        if filters_in.get("person_name") else None),
        "media_sources": media_sources,
        "resolutions": resolutions,
    }

    sort = str(raw.get("sort") or ("chart" if chart else "rating"))
    if sort not in SORTS:
        raise ValueError(f"未知排序：{sort}")
    if sort == "chart" and not chart:
        raise ValueError("按榜单序排序必须先选榜单")
    try:
        limit = int(raw.get("limit", DEFAULT_LIMIT))
    except (TypeError, ValueError):
        raise ValueError("成员上限必须是整数") from None
    if limit < 0 or limit > HARD_LIMIT:
        raise ValueError(f"成员上限需在 0~{HARD_LIMIT} 之间（0 = 不限，仍受硬顶约束）")

    refresh_in = raw.get("refresh") or {}
    mode = str(refresh_in.get("mode") or "daily")
    if mode not in REFRESH_MODES:
        raise ValueError(f"未知刷新模式：{mode}")
    rtime = refresh_in.get("time") or DEFAULT_REFRESH_TIME
    if mode in ("daily", "weekly"):
        m = _TIME_RE.match(str(rtime).strip())
        if not m:
            raise ValueError("刷新时间必须是 HH:MM 格式")
        rtime = f"{m.group(1)}:{m.group(2)}"
    try:
        weekday = int(refresh_in.get("weekday") or 0)
    except (TypeError, ValueError):
        raise ValueError("刷新星期非法") from None
    refresh = {"mode": mode, "time": rtime, "weekday": weekday % 7}

    return {
        "version": 1,
        "content_types": content_types,
        "source_library_ids": source_library_ids,
        "chart": chart,
        "filters": filters,
        "sort": sort,
        "limit": limit,
        "refresh": refresh,
    }


def parse_rule(library) -> dict:
    """读库行上的规则 JSON 并规范化；坏数据抛 ValueError。"""
    raw = getattr(library, "dynamic_rule", None)
    if not raw:
        raise ValueError("动态库未配置规则")
    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"动态库规则损坏：{exc}") from exc
    return normalize_rule(data)


def collection_type_for(rule: dict) -> str:
    """按内容类型派生 CollectionType（Views 上报口径与虚拟库先例一致）。"""
    types = rule.get("content_types") or list(CONTENT_TYPES)
    if types == ["movie"]:
        return "movies"
    if types == ["series"]:
        return "tvshows"
    return "mixed"


# ---------------------------------------------------------------------------
# 成员计算（预览与刷新共用；纯计算不写库）
# ---------------------------------------------------------------------------

def _width_bucket(width) -> str | None:
    """无文件名分辨率时按探测宽度分档（近似口径，仅作筛选兜底）。"""
    w = width or 0
    if w >= 3000:
        return "2160p"
    if w >= 1700:
        return "1080p"
    if w >= 1100:
        return "720p"
    if w > 0:
        return "480p"
    return None


def _derived_source_set(item) -> set[str]:
    """从 file_path basename 派生发行来源集合（与 DTO 层同口径）。

    REMUX 文件解析器口径是 BluRay，这里同时把 REMUX 作为附加值放进
    集合：选 BluRay 命中它、选 REMUX 也命中它，互不耽误。
    """
    path = getattr(item, "file_path", None) or ""
    if not path:
        return set()
    base = path.rsplit("/", 1)[-1]
    out: set[str] = set()
    src = parse_filename(base).get("source")
    if src:
        out.add(src)
    if _REMUX_RE.search(base):
        out.add("REMUX")
    return out


def _derived_resolution(item) -> str | None:
    path = getattr(item, "file_path", None) or ""
    if path:
        res = parse_filename(path.rsplit("/", 1)[-1]).get("resolution")
        if res:
            return res
    return _width_bucket(getattr(item, "width", 0))


def _source_library_ids(db, rule: dict) -> list[int]:
    """候选来源库：管理员指定 ∩ 现存 local 库；未指定 = 全部 local 库。"""
    all_local = [row[0] for row in db.query(em.Library.id)
                 .filter(em.Library.kind == "local").all()]
    wanted = rule.get("source_library_ids") or []
    if not wanted:
        return all_local
    keep = set(all_local)
    return [lid for lid in wanted if lid in keep]


def _dedupe_by_identity(rows: list) -> list:
    """按身份去重（货架「案 A」口径）：同一部片在多个来源库各有一份
    时只留一个成员。

    身份键与 library_covers 的代表归一键同格式（复用其
    _identity_key_of）：tmdb 优先、次 imdb；两列都缺时回退
    external_ids 里的 tmdb/imdb（解析复用 identity_gate
    _external_ids_map）；仍无身份的条目按条目自身
    （item:<id>），永不互相去重。

    代表选取与 library_covers.resolve_library_representative /
    _pick_virtual_representative 同规则：同身份键只留最低 id 行。
    代表占该身份在 rows 中首次出现的位置（榜单路径即最好名次），
    其余顺序不变；最终 rank 由调用方按返回顺序连续重排。
    """
    from backend.emby_server.library_covers import _identity_key_of

    def _key(item) -> str:
        tmdb = (getattr(item, "tmdb_id", None) or "").strip()
        imdb = (getattr(item, "imdb_id", None) or "").strip()
        if not tmdb or not imdb:
            ext = identity_gate._external_ids_map(item)
            tmdb = tmdb or str(ext.get("tmdb") or "").strip()
            imdb = imdb or str(ext.get("imdb") or "").strip()
        return _identity_key_of(tmdb, imdb) or f"item:{item.id}"

    order: list = []
    reps: dict = {}
    for item in rows:
        key = _key(item)
        rep = reps.get(key)
        if rep is None:
            reps[key] = item
            order.append(key)
        elif item.id < rep.id:
            reps[key] = item
    return [reps[key] for key in order]


def compute_members(db, rule: dict) -> dict:
    """按规则计算成员（不写库）。

    返回 {members: [{item_id, rank, source}], stats: {chart_returned,
    matched_local, after_filters, total}}。榜单拉取失败抛 ChartError。
    """
    stats = {"chart_returned": 0, "matched_local": 0, "after_filters": 0}
    chart = rule.get("chart")
    chart_rank: dict[tuple[str, str], int] = {}
    if chart:
        entries = fetch_chart_entries(chart)
        stats["chart_returned"] = len(entries)
        chart_rank = {entry: i for i, entry in enumerate(entries)}

    lib_ids = _source_library_ids(db, rule)
    if not lib_ids:
        return {"members": [], "stats": {**stats, "total": 0}}

    def _base_query():
        q = (
            db.query(em.MediaItem)
            .filter(
                em.MediaItem.item_type.in_(rule["content_types"]),
                em.MediaItem.library_id.in_(lib_ids),
                em.MediaItem.deleted_at.is_(None),
                em.MediaItem.merged_into_id.is_(None),
                em.MediaItem.is_hidden == False,  # noqa: E712 — 货架口径
            )
        )
        if identity_gate.gate_enabled():
            q = q.filter(identity_gate.identity_clause())
        return q

    if chart:
        # 榜单交集率单独统计（不带本地条件）：管理员要能看清「榜单 N 条
        # → 本地有 M 条」，不能被条件过滤后的数字冒充（设计稿 §4）。
        light = (
            _base_query()
            .with_entities(em.MediaItem.tmdb_id, em.MediaItem.item_type)
            .all()
        )
        local_keys = {
            (str(tid), "movie" if itype == "movie" else "tv")
            for tid, itype in light if tid
        }
        stats["matched_local"] = sum(1 for e in chart_rank if e in local_keys)

    q = _base_query()
    f = rule.get("filters") or {}
    if f.get("genres"):
        if facets.ensure_ready(db):
            cond = facets.candidate_condition(facets.KIND_GENRE, f["genres"], db)
            if cond is not None:
                q = q.filter(cond)
        else:
            q = q.filter(or_(*[em.MediaItem.genres.ilike(f"%{g}%")
                               for g in f["genres"]]))
    if f.get("year_min") is not None:
        q = q.filter(em.MediaItem.production_year >= f["year_min"])
    if f.get("year_max") is not None:
        q = q.filter(em.MediaItem.production_year <= f["year_max"])
    if f.get("rating_min") is not None:
        q = q.filter(em.MediaItem.community_rating >= f["rating_min"])
    if f.get("person_tmdb_id") or f.get("person_name"):
        subq = db.query(em.EmbyPerson.item_id)
        if f.get("person_tmdb_id"):
            subq = subq.filter(
                em.EmbyPerson.person_tmdb_id == str(f["person_tmdb_id"]))
        else:
            subq = subq.filter(em.EmbyPerson.name == f["person_name"])
        q = q.filter(em.MediaItem.id.in_(subq))

    rows = q.all()

    if chart:
        kept = []
        for item in rows:
            if not item.tmdb_id:
                continue
            key = (str(item.tmdb_id),
                   "movie" if item.item_type == "movie" else "tv")
            if key in chart_rank:
                kept.append((chart_rank[key], item))
        kept.sort(key=lambda pair: pair[0])
        rows = [item for _, item in kept]

    want_sources = set(f.get("media_sources") or [])
    want_res = set(f.get("resolutions") or [])
    if want_sources or want_res:
        filtered = []
        for item in rows:
            if want_sources and not (_derived_source_set(item) & want_sources):
                continue
            if want_res and _derived_resolution(item) not in want_res:
                continue
            filtered.append(item)
        rows = filtered
    stats["after_filters"] = len(rows)

    sort = rule.get("sort") or "rating"
    if sort == "rating":
        rows.sort(key=lambda it: (
            it.community_rating is None, -(it.community_rating or 0), it.id))
    elif sort == "year_desc":
        rows.sort(key=lambda it: (
            it.production_year is None, -(it.production_year or 0), it.id))
    elif sort == "date_added_desc":
        rows.sort(key=lambda it: it.id)
        rows.sort(key=lambda it: it.date_added or datetime.min, reverse=True)
    elif sort == "name":
        rows.sort(key=lambda it: (it.sort_name or it.name or "", it.id))
    # sort == 'chart' 时 rows 已按榜单序排好，不再重排

    # 按身份去重（同片多份只留一个代表，见 _dedupe_by_identity）；
    # limit 在去重后计数，after_filters 仍是去重前的过滤后行数。
    rows = _dedupe_by_identity(rows)

    limit = rule.get("limit", DEFAULT_LIMIT)
    cap = HARD_LIMIT if not limit else min(int(limit), HARD_LIMIT)
    rows = rows[:cap]

    source_tag = f"chart:{chart['source']}" if chart else "local"
    members = [
        {"item_id": item.id, "rank": i, "source": source_tag}
        for i, item in enumerate(rows)
    ]
    return {"members": members, "stats": {**stats, "total": len(members)}}


# ---------------------------------------------------------------------------
# 刷新（原子换代 + 失败保留）与调度
# ---------------------------------------------------------------------------

def compute_next_refresh(rule: dict, base: datetime) -> datetime | None:
    """按规则刷新计划算下一次时刻（本地 naive 时间，与全仓口径一致）。"""
    refresh = rule.get("refresh") or {}
    mode = refresh.get("mode") or "daily"
    if mode == "manual":
        return None
    if mode == "hourly":
        return base + timedelta(hours=1)
    hh, mm = (refresh.get("time") or DEFAULT_REFRESH_TIME).split(":")
    at = base.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)
    if mode == "daily":
        return at if at > base else at + timedelta(days=1)
    # weekly：本周的 weekday 定点，过了就下周
    weekday = int(refresh.get("weekday") or 0) % 7
    delta = (weekday - base.weekday()) % 7
    candidate = at + timedelta(days=delta)
    if candidate <= base:
        candidate += timedelta(days=7)
    return candidate


def current_generation(db, library_id: int) -> int:
    """当前成员代号（无成员 = 0）。"""
    from sqlalchemy import func
    val = (
        db.query(func.max(em.DynamicLibraryItem.generation))
        .filter(em.DynamicLibraryItem.library_id == library_id)
        .scalar()
    )
    return int(val or 0)


def refresh_library(db, library, *, claim: bool = True) -> dict:
    """刷新一个动态库：成功换代、失败保留旧成员。返回结果摘要 dict。

    claim=True 时先抢占用（next_refresh_at 推后租约期）；抢不到说明
    别的进程正在刷，直接返回 skipped。手动刷新与调度共用本函数。
    """
    if not dynamic_libraries_enabled():
        return {"status": "skipped", "reason": "disabled"}
    if getattr(library, "kind", None) != KIND_DYNAMIC:
        return {"status": "skipped", "reason": "not_dynamic"}
    now = datetime.now()
    if claim:
        claimed = (
            db.query(em.Library)
            .filter(
                em.Library.id == library.id,
                or_(
                    em.Library.last_refresh_status.is_(None),
                    em.Library.last_refresh_status != "running",
                    em.Library.next_refresh_at.is_(None),
                    em.Library.next_refresh_at <= now,
                ),
            )
            .update(
                {em.Library.last_refresh_status: "running",
                 em.Library.next_refresh_at: now + timedelta(
                     minutes=CLAIM_LEASE_MINUTES)},
                synchronize_session=False,
            )
        )
        db.commit()
        if not claimed:
            return {"status": "skipped", "reason": "already_running"}
        db.refresh(library)

    def _fail(message: str, rule: dict | None) -> dict:
        library.last_refresh_status = "failed"
        library.last_refresh_error = message[:500]
        if rule is not None:
            library.next_refresh_at = compute_next_refresh(rule, datetime.now())
        db.commit()
        return {"status": "failed", "error": message}

    try:
        rule = parse_rule(library)
    except ValueError as exc:
        return _fail(str(exc), None)

    try:
        result = compute_members(db, rule)
    except ChartError as exc:
        return _fail(str(exc), rule)
    except Exception as exc:  # noqa: BLE001 — 计算异常按失败保留，不许拖垮调度
        logger.warning("动态库 %s 计算异常：%s", library.id, exc, exc_info=True)
        return _fail(f"计算异常：{exc}", rule)

    members = result["members"]
    if not members:
        # 空结果保护：榜单为空/匹配为 0/条件过严一律按失败保留旧成员
        # （照 library_scope「空不能等于全隐藏」的既有教训）。
        return _fail("本次计算成员为空，已保留上次成员", rule)

    try:
        gen = current_generation(db, library.id) + 1
        db.bulk_insert_mappings(
            em.DynamicLibraryItem,
            [
                {"library_id": library.id, "item_id": m["item_id"],
                 "rank": m["rank"], "source": m["source"],
                 "generation": gen, "created_at": now}
                for m in members
            ],
        )
        db.query(em.DynamicLibraryItem).filter(
            em.DynamicLibraryItem.library_id == library.id,
            em.DynamicLibraryItem.generation < gen,
        ).delete(synchronize_session=False)
        library.item_count = len(members)
        library.last_refresh_at = now
        library.last_refresh_status = "ok"
        library.last_refresh_error = None
        library.refresh_stats = json.dumps(result["stats"], ensure_ascii=False)
        library.next_refresh_at = compute_next_refresh(rule, now)
        # 列表缓存按库版本号失效：成员换代不碰条目行，必须显式 bump
        # 本库版本，否则客户端列表在 TTL 内还是旧成员（见 items_dedup_cache）。
        from backend.emby_server.items_dedup_cache import (
            bump_library_item_versions,
        )
        bump_library_item_versions(db, [library.id], force=True)
        db.commit()
    except Exception as exc:  # noqa: BLE001 — 换代失败整体回滚，旧成员完好
        db.rollback()
        logger.warning("动态库 %s 换代失败：%s", library.id, exc, exc_info=True)
        return _fail(f"换代失败：{exc}", rule)
    return {"status": "ok", "stats": result["stats"], "generation": gen}


def _tick() -> None:
    """一次调度检查：刷到期动态库。异常只记日志，线程永不退出。"""
    if not dynamic_libraries_enabled():
        return
    db = SessionLocal()
    try:
        now = datetime.now()
        libs = (
            db.query(em.Library)
            .filter(
                em.Library.kind == KIND_DYNAMIC,
                em.Library.is_enabled == True,  # noqa: E712
                em.Library.next_refresh_at.isnot(None),
                em.Library.next_refresh_at <= now,
            )
            .order_by(em.Library.next_refresh_at)
            .limit(MAX_LIBS_PER_TICK)
            .all()
        )
        due_ids = [lib.id for lib in libs]
    finally:
        db.close()
    for lib_id in due_ids:
        sess = SessionLocal()
        try:
            lib = sess.query(em.Library).filter(em.Library.id == lib_id).first()
            if lib is None:
                continue
            result = refresh_library(sess, lib)
            if result.get("status") == "failed":
                logger.warning("动态库 %s 定时刷新失败：%s",
                               lib_id, result.get("error"))
            elif result.get("status") == "ok":
                logger.info("动态库 %s 定时刷新完成：%s",
                            lib_id, result.get("stats"))
        except Exception as exc:  # noqa: BLE001 — 单库失败不阻塞其它库
            logger.warning("动态库 %s 定时刷新异常：%s", lib_id, exc)
            try:
                sess.rollback()
            except Exception:  # noqa: BLE001
                pass
        finally:
            sess.close()


_SCHEDULER_STARTED = False
_SCHEDULER_LOCK = threading.Lock()


def start_dynamic_library_scheduler() -> bool:
    """启动动态库刷新调度线程（同一进程只启动一次；daemon）。"""
    global _SCHEDULER_STARTED
    with _SCHEDULER_LOCK:
        if _SCHEDULER_STARTED:
            return False
        _SCHEDULER_STARTED = True

    def _loop() -> None:
        while True:
            threading.Event().wait(CHECK_INTERVAL)
            try:
                _tick()
            except Exception as exc:  # noqa: BLE001 — 调度线程绝不能退出
                logger.warning("动态库调度检查异常：%s", exc)

    threading.Thread(target=_loop, daemon=True,
                     name="dynamic-library-scheduler").start()
    logger.info("动态媒体库调度已启动（每 %s 秒检查一次）", CHECK_INTERVAL)
    return True


# ---------------------------------------------------------------------------
# 管理端字典（表单渲染的唯一数据源）
# ---------------------------------------------------------------------------

def sources_payload(db) -> dict:
    """榜单源注册表 + 本地条件字典 + 来源库列表，供建库表单渲染。"""
    genres: list[str] = []
    try:
        genres = facets.kind_values(db, facets.KIND_GENRE)
    except Exception as exc:  # noqa: BLE001 — 字典失败不许拖垮表单
        logger.warning("动态库流派字典读取失败：%s", exc)
    libraries = [
        {"id": lib.id, "name": lib.name}
        for lib in db.query(em.Library)
        .filter(em.Library.kind == "local")
        .order_by(em.Library.id)
        .all()
    ]
    return {
        "charts": chart_sources(),
        "genres": genres,
        "media_sources": MEDIA_SOURCE_VALUES,
        "resolutions": RESOLUTION_VALUES,
        "sorts": [
            {"value": "chart", "label": "榜单顺序"},
            {"value": "rating", "label": "评分从高到低"},
            {"value": "year_desc", "label": "年份从新到旧"},
            {"value": "date_added_desc", "label": "入库从新到旧"},
            {"value": "name", "label": "名称"},
        ],
        "refresh_modes": [
            {"value": "manual", "label": "只手动刷新"},
            {"value": "hourly", "label": "每小时"},
            {"value": "daily", "label": "每天定点"},
            {"value": "weekly", "label": "每周定点"},
        ],
        "libraries": libraries,
        "hard_limit": HARD_LIMIT,
        "default_limit": DEFAULT_LIMIT,
    }


def library_dynamic_payload(library) -> dict | None:
    """列表回显用的动态库状态块（非动态库返回 None）。"""
    if getattr(library, "kind", None) != KIND_DYNAMIC:
        return None
    stats = None
    if library.refresh_stats:
        try:
            stats = json.loads(library.refresh_stats)
        except (TypeError, ValueError):
            stats = None
    rule = None
    if library.dynamic_rule:
        try:
            rule = json.loads(library.dynamic_rule)
        except (TypeError, ValueError):
            rule = None
    return {
        "rule": rule,
        "last_refresh_at": (library.last_refresh_at.isoformat()
                            if library.last_refresh_at else None),
        "last_refresh_status": library.last_refresh_status,
        "last_refresh_error": library.last_refresh_error,
        "next_refresh_at": (library.next_refresh_at.isoformat()
                            if library.next_refresh_at else None),
        "member_count": library.item_count or 0,
        "refresh_stats": stats,
    }


__all__ = [
    "KIND_DYNAMIC",
    "HARD_LIMIT",
    "DEFAULT_LIMIT",
    "MEDIA_SOURCE_VALUES",
    "RESOLUTION_VALUES",
    "ChartError",
    "chart_sources",
    "compute_members",
    "compute_next_refresh",
    "current_generation",
    "dynamic_libraries_enabled",
    "fetch_chart_entries",
    "library_dynamic_payload",
    "normalize_rule",
    "parse_rule",
    "collection_type_for",
    "refresh_library",
    "sources_payload",
    "start_dynamic_library_scheduler",
]
