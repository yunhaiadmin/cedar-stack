"""站点信息（公开端点）

前端在启动时读一次这里，决定顶栏站名 / 登录页标题 / 浏览器标题 / 主题色。
**不需要鉴权**：这些信息本来就要显示给未登录的访客看（登录页），其中也不含任何凭据——
私钥、API Key 之类一律不出现在这里。

值来自「站点与品牌」能力（后台「系统设置」里填），非法值由能力模块自己回落——
主题色的十六进制校验与 Logo 的协议校验都在 ``backend/integrations/branding.py``。
"""
from __future__ import annotations

import logging
import threading
import time

from fastapi import APIRouter, Depends, Request
from sqlalchemy import and_, func, or_
from sqlalchemy.orm import Session

from backend import realms
from backend.database import get_db
from backend.emby_server.models import Library, MediaItem
from backend.emby_server.portal import resolve_emby_base_url
from backend.emby_server.public_url import client_base_url, configured_public_url
from backend.integrations import branding as branding_capability
from backend.integrations import community as community_capability
from backend.integrations import landing_content as landing_capability
from backend.integrations import privacy_policy as privacy_policy_capability
from backend.integrations import site_drawer as site_drawer_capability
from backend.integrations import store
from backend.tg_bind import get_bot_username

logger = logging.getLogger(__name__)

site_router = APIRouter(prefix="/api/site", tags=["站点信息"])


@site_router.get("/branding")
def get_branding(db: Session = Depends(get_db)):
    """站点名称 / Logo / 主题色 / SEO（公开）"""
    return branding_capability.public_info(db)


@site_router.get("/plugins")
def get_plugins(db: Session = Depends(get_db)) -> dict:
    """插件启停状态（公开只读，G4 落点）：前端据此决定插件入口显隐
    （如工单入口）。

    形状 ``{"plugins": {id: {"enabled": bool, "status": str}}}``，
    覆盖全部已登记插件（含已卸载墓碑）。读注册表失败一律回落
    ``{"plugins": {}}``——调用方对缺失 id 按「内置默认」处理，
    公开端点绝不能 500 拖垮前端启动。
    """
    try:
        from backend.plugins import registry

        plugins = {}
        for row in registry.list_rows(db):
            plugins[row.id] = {
                "enabled": row.status == registry.STATUS_ENABLED,
                "status": row.status,
            }
        return {"plugins": plugins}
    except Exception:
        logger.warning("读取插件状态失败，按空表回落", exc_info=True)
        return {"plugins": {}}


@site_router.get("/web-softdecode")
def get_web_softdecode(db: Session = Depends(get_db)) -> dict:
    """网页软解开关（公开，只读下发一个布尔值）

    播放页起播前读一次：关 = 保持现状（浏览器解不了就出解码提示卡）；
    开 = 浏览器硬解失败时改走站内自编 LGPL wasm 软解。读取异常回落
    关——公开端点绝不能 500 拖垮播放页。
    """
    try:
        return {"enabled": store.get_value(db, "web_softdecode_enabled", "false") == "true"}
    except Exception:
        logger.warning("读取网页软解开关失败，按关处理", exc_info=True)
        return {"enabled": False}


# 抽屉读取彻底失败时的最小兜底：只含站内既有路由与内置入口，
# 保证落地页菜单在任何故障下仍可导航（不依赖 DB 现值）。
_DRAWER_FALLBACK: dict = {
    "nav_items": [
        {"icon": "home", "label": "首页", "url": "/", "external": False},
        {"icon": "tag", "label": "定价", "url": "/pricing", "external": False},
    ],
    "channels_title": "社区渠道",
    "channels": [],
    "cta": {"label": "进入后台", "url": ""},
}


@site_router.get("/drawer")
def get_site_drawer(db: Session = Depends(get_db)) -> dict:
    """官网菜单抽屉内容（公开）：导航项 / 社区渠道卡片 / 底按钮。

    值来自 site_drawer 能力（后台「官网菜单抽屉」配置，未配时回落
    旧社区渠道配置与站内既有路由）。只下发启用且链接合法的项；
    读取异常回落最小默认——公开端点绝不能 500 拖垮落地页。
    """
    try:
        return site_drawer_capability.public_info(db)
    except Exception:
        logger.warning("读取官网菜单抽屉配置失败，按默认处理", exc_info=True)
        return _DRAWER_FALLBACK


@site_router.get("/privacy-policy")
def get_privacy_policy(db: Session = Depends(get_db)) -> dict:
    """隐私政策正文（公开）：后台「隐私政策」卡片保存的 Markdown。

    未配（markdown 为空）时前端回落 PrivacyView 内置的现行写死
    正文。读取异常同样回落空——公开端点绝不能 500 拖垮政策页。
    """
    try:
        return privacy_policy_capability.public_info(db)
    except Exception:
        logger.warning("读取隐私政策正文失败，按内置正文处理", exc_info=True)
        return {"markdown": "", "has_custom": False}


@site_router.get("/landing")
def get_landing_content(db: Session = Depends(get_db)) -> dict:
    """官网落地页文案（公开）：首屏/合作方/设备/展示/卖点整份文本。

    值来自 landing_content 能力（后台「官网内容」页编辑，未配时
    回落现行写死文案的逐字转写）。恒下发完整结构，前端直接渲染；
    读取异常回落默认文案——公开端点绝不能 500 拖垮官网首页。
    """
    try:
        return landing_capability.public_info(db)
    except Exception:
        logger.warning("读取官网落地页文案失败，按默认文案处理", exc_info=True)
        return landing_capability.default_config()


@site_router.get("/community")
def get_community(db: Session = Depends(get_db)) -> dict:
    """官网菜单面板的文档外链与社区渠道（公开）

    值来自「官网社区渠道」能力（后台「系统设置」里填）。只下发真正要显示
    的项：未配的文档地址返回空串、关闭或没填链接的渠道格不在列表里，
    前端据此决定渲染与否。读取异常回落全空——公开端点绝不能 500 拖垮官网。
    """
    try:
        return community_capability.public_info(db)
    except Exception:
        logger.warning("读取官网社区渠道配置失败，菜单面板将只显示固定导航", exc_info=True)
        return {"docs_url": "", "channels": []}


@site_router.get("/tg-login-entry")
def get_tg_login_entry(db: Session = Depends(get_db)) -> dict:
    """登录页「用 Telegram 登录」入口所需的机器人公开用户名（公开）

    登录页据此决定是否渲染 TG 登录入口：点入口跳到机器人私聊，
    在主菜单点「一键免密进入控制面板」即可免密登录。这里只暴露
    机器人的公开用户名（本来就印在机器人主页上，任何人可见），
    不含 token 等任何凭据。未配置机器人时返回空串，前端不渲染入口；
    读取异常同样回落空串——公开端点绝不能 500 拖垮登录页。
    """
    try:
        bot_username = get_bot_username(db)
    except Exception:
        logger.warning("获取 Telegram 机器人用户名失败，登录入口将不展示", exc_info=True)
        bot_username = ""
    return {"bot_username": bot_username or ""}


# 官网片库数字（公开）：服务端缓存 10 分钟。数字随入库缓慢变化，没必要
# 每个访客都打全表 COUNT；失败负缓存 30 秒，DB 故障时有旧值回旧值、没旧值
# 回全 0（前端据此回落页面内置的快照值）——公开端点绝不能 500 拖垮官网。
_LIBRARY_STATS_TTL = 600
_LIBRARY_STATS_FAIL_TTL = 30
_LIBRARY_STATS_EMPTY = {"works": 0, "episodes": 0, "total_items": 0, "libraries": 0}
_library_stats_cache: dict = {"at": None, "fail_at": None, "data": None}
# single-flight 锁：TTL 到期瞬间只放一个线程重数，其余直接回旧值
_library_stats_lock = threading.Lock()


def _count_library_stats(db: Session) -> dict:
    """片库四数，口径与官网快照定义一致（2026-11-15 已用生产库逐项核对）。

    可见行 = ORM 口径（deleted_at IS NULL AND merged_into_id IS NULL）：
    软删除行与合并副本不算，否则会虚高两个数量级。
    works = 电影 + 剧集；episodes = 单集；total_items = 全部类型可见行；
    libraries = 启用的媒体库数。
    """
    rows = (
        db.query(MediaItem.item_type, func.count(MediaItem.id))
        .filter(
            MediaItem.deleted_at.is_(None),
            MediaItem.merged_into_id.is_(None),
        )
        .group_by(MediaItem.item_type)
        .all()
    )
    counts = dict(rows)
    libraries = (
        db.query(func.count(Library.id))
        .filter(Library.is_enabled == True)  # noqa: E712
        .scalar()
    )
    return {
        "works": int(counts.get("movie", 0)) + int(counts.get("series", 0)),
        "episodes": int(counts.get("episode", 0)),
        "total_items": int(sum(counts.values())),
        "libraries": int(libraries or 0),
    }


def _library_stats_fresh(now: float) -> bool:
    at = _library_stats_cache.get("at")
    return (
        _library_stats_cache.get("data") is not None
        and at is not None
        and now - at < _LIBRARY_STATS_TTL
    )


def _library_stats_payload() -> dict:
    return _library_stats_cache.get("data") or dict(_LIBRARY_STATS_EMPTY)


@site_router.get("/library-stats")
def get_library_stats(db: Session = Depends(get_db)) -> dict:
    """官网首页片库数据行（公开）

    回四个实时数：影视作品（电影+剧集）、剧集单集、条目总计、启用媒体库数。
    前端取整呈现（22,000+ / 29万+ / 33万+），接口失败或回全 0 时前端回落
    页面内置的快照值，官网不会因此开天窗。
    """
    now = time.monotonic()
    if _library_stats_fresh(now):
        return _library_stats_payload()
    fail_at = _library_stats_cache.get("fail_at")
    if fail_at is not None and now - fail_at < _LIBRARY_STATS_FAIL_TTL:
        return _library_stats_payload()
    # single-flight：拿不到锁说明已有线程在重数，直接回旧值（没旧值回全 0）
    if not _library_stats_lock.acquire(blocking=False):
        return _library_stats_payload()
    try:
        # 拿锁后二次检查：等待期间可能已被别的线程刷过
        now = time.monotonic()
        if _library_stats_fresh(now):
            return _library_stats_payload()
        fail_at = _library_stats_cache.get("fail_at")
        if fail_at is not None and now - fail_at < _LIBRARY_STATS_FAIL_TTL:
            return _library_stats_payload()
        try:
            fresh = _count_library_stats(db)
        except Exception:
            logger.warning("官网片库数字统计失败，回旧值/全 0 兜底", exc_info=True)
            _library_stats_cache["fail_at"] = now
            return _library_stats_payload()
        _library_stats_cache["at"] = now
        _library_stats_cache["fail_at"] = None
        _library_stats_cache["data"] = fresh
        return fresh
    finally:
        _library_stats_lock.release()


# 登录页海报拼贴（公开）：服务端缓存 10 分钟，海报不常变
_LOGIN_POSTERS_TTL = 600
# 失败负缓存：DB 抖动期间留 30 秒窗口，避免每个请求都重打全表随机查询
_LOGIN_POSTERS_FAIL_TTL = 30
# at 初值用 None 表示"从未刷新"：monotonic() 起点是系统启动时刻，
# 用 0.0 会在开机不足 TTL 时误判缓存新鲜，导致登录页持续空白。
# 没配 EMBY_PUBLIC_URL 时按推断出的基址分桶，避免第一个请求的 Host 在 TTL 内
# 覆盖所有人的 emby_base_url。配了公开地址则全站一个桶：基址不看 Host，
# 再按请求分桶只会让随机 Host 把桶撑满并挤掉唯一有用的条目。
# 推断桶有上限，多出来的按最久未刷新丢弃。
_LOGIN_POSTERS_MAX_KEYS = 32
_login_posters_cache: dict = {"entries": {}}
# single-flight 锁：TTL 到期瞬间只放一个线程去刷，其余直接返回旧缓存
_login_posters_lock = threading.Lock()


def _poster_cache_key(request: Request | None) -> str:
    """配了 EMBY_PUBLIC_URL 时返回固定桶；否则返回本次请求推断出的基址。"""
    try:
        if configured_public_url():
            return ""
        return client_base_url(request) or ""
    except Exception:
        return ""


def _poster_entries() -> dict:
    entries = _login_posters_cache.get("entries")
    if not isinstance(entries, dict):
        entries = {}
        _login_posters_cache["entries"] = entries
    return entries


def _poster_fresh(entry: dict, now: float) -> bool:
    at = entry.get("at")
    if at is None:
        return False
    ttl = _LOGIN_POSTERS_TTL if entry.get("items") else _LOGIN_POSTERS_FAIL_TTL
    return now - at < ttl


def _poster_payload(entry: dict | None) -> dict:
    if not entry:
        return {"items": [], "emby_base_url": ""}
    return {
        "items": entry.get("items") or [],
        "emby_base_url": entry.get("emby_base_url") or "",
    }


def _remember_poster_entry(key: str, entry: dict) -> None:
    entries = _poster_entries()
    entries[key] = entry
    overflow = len(entries) - _LOGIN_POSTERS_MAX_KEYS
    if overflow <= 0:
        return
    # 刚写入的这一桶先留下。它的 at 往往还是 None，若参与「最旧」排序会排在最前，
    # 然后被跳过，上限就漏掉一格，随机 Host 仍能把桶撑过上限。
    ranked = sorted(
        (k for k in entries if k != key),
        key=lambda k: entries[k].get("at") or 0,
    )
    for stale_key in ranked[:overflow]:
        entries.pop(stale_key, None)


@site_router.get("/login-posters")
def get_login_posters(db: Session = Depends(get_db), request: Request = None):
    """登录页背景海报拼贴用到的条目（公开）

    只返回 32 位 guid + 片名：图片 URL 由前端用已公开的
    ``/emby/Items/{id}/Images/Primary`` 端点拼装，不暴露文件路径、
    播放地址或任何用户数据。异常时返回空列表，前端回退静态背景。

    ``emby_base_url`` 与 ``GET /api/user/emby/server`` 的 ``base_url``
    同源（``resolve_emby_base_url``）：登录页未登录拿不到 EA 地址，
    前端据此拼出 EA 上的海报直链，避免相对路径被反代到错误的后端。
    """
    key = _poster_cache_key(request)
    now = time.monotonic()
    entry = _poster_entries().get(key)
    # 命中本基址的缓存（含失败后的负缓存窗口）直接返回
    if entry is not None and _poster_fresh(entry, now):
        return _poster_payload(entry)
    # single-flight：拿不到锁说明已有线程在刷，直接返回这一桶的旧缓存
    # （哪怕已过期，旧海报也比并发打爆 DB 好）。不能把别的 Host 的地址拿来顶上。
    if not _login_posters_lock.acquire(blocking=False):
        return _poster_payload(_poster_entries().get(key))
    try:
        # 拿锁后二次检查：等待期间可能已被别的线程刷过
        now = time.monotonic()
        entry = _poster_entries().get(key)
        if entry is not None and _poster_fresh(entry, now):
            return _poster_payload(entry)
        if entry is None:
            entry = {"at": None, "items": [], "emby_base_url": ""}
            _remember_poster_entry(key, entry)
        try:
            rows = (
                db.query(MediaItem.guid, MediaItem.name)
                .filter(
                    MediaItem.deleted_at.is_(None),
                    MediaItem.is_hidden == False,  # noqa: E712  # PA-011
                    MediaItem.item_type.in_(("movie", "series")),
                    or_(
                        and_(
                            MediaItem.poster_path.isnot(None),
                            MediaItem.poster_path != "",
                        ),
                        and_(
                            MediaItem.primary_image_url.isnot(None),
                            MediaItem.primary_image_url != "",
                        ),
                    ),
                )
                .order_by(func.random())
                .limit(36)
                .all()
            )
            items = [{"id": r.guid, "name": r.name} for r in rows]
            # EA 地址：与 /api/user/emby/server 的 base_url 同一配置源（不硬编码）
            # 与查询同处 try：active_realm_id / resolve_emby_base_url 都会读 DB、都可能抛异常，
            # 必须一并兜底，否则前端拿不到降级响应
            emby_base_url = resolve_emby_base_url(db, realms.active_realm_id(db), request) or ""
        except Exception:
            logger.exception("login-posters 查询失败")
            # 失败也推进 at（保留旧 items）：负缓存 30 秒，避免 DB 抖动期故障放大
            entry["at"] = now
            return _poster_payload(entry)
        entry["at"] = now
        entry["items"] = items
        entry["emby_base_url"] = emby_base_url
        return {"items": items, "emby_base_url": emby_base_url}
    finally:
        _login_posters_lock.release()


__all__ = ["site_router"]
