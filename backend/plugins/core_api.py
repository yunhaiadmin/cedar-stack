"""插件 core_api 门面（契约 1.1 新增，插件化批 0 / design-4 G1）。

插件要碰核心能力只许经 ``ctx.core.*``：门面方法只转调核心现有
单点（entitlements / sub_accounts / codes / governance / tmdb 单例 /
servers / notifications / admin_core._audit），不写新业务规则、
不内置业务默认值（横切只许一套、额度只许核心算）。库内只读查询
按核心现有口径（未删除/未隐藏）直查条目表——那是数据读取，
不是业务规则，且不许反向 import api 层。

async 单点的同步桥与 reminders / governance_report 现行
``asyncio.run`` 口径一致；调用线程已有事件循环时（如 api 进程的
分发线程）改在独立线程里跑新循环，避免阻塞与重入。
"""
from __future__ import annotations

import asyncio
import logging
import threading
from typing import Optional

logger = logging.getLogger(__name__)


class CoreCapabilityUnavailable(RuntimeError):
    """门面能力尚未收编时的响亮失败：不许静默假成功。（MP 手动
    通道已于批 2 收编，不再走本异常；保留给后续未收编能力用。）"""


def _run_coro(coro_factory):
    """同步执行一个协程工厂：无运行中循环走 asyncio.run；有则在
    独立线程里跑自己的循环并等结果（异常原样抛回）。"""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro_factory())
    box: dict = {}

    def _target():
        try:
            box["value"] = asyncio.run(coro_factory())
        except BaseException as exc:  # noqa: BLE001 — 原样带回调用线程
            box["error"] = exc

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    thread.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _load_user(db, user_id: int):
    from backend import models

    return (db.query(models.WebUser)
            .filter(models.WebUser.id == int(user_id)).first())


class _Entitlements:
    """订阅权益只读：返回套餐声明值或 None，插件不许自算额度。"""

    def get(self, db, user_id: int, key: str,
            realm_id: Optional[int] = None) -> Optional[int]:
        from backend import entitlements

        return entitlements.get_user_entitlement(
            db, int(user_id), key, realm_id=realm_id)


class _Accounts:
    """子账号/家庭关系只读（额度合并口径在核心 sub_accounts）。"""

    def effective_user(self, db, user_id: int):
        from backend import sub_accounts

        user = _load_user(db, user_id)
        if user is None:
            return None
        return sub_accounts.effective_user(db, user)

    def effective_user_id(self, db, user_id: int) -> Optional[int]:
        from backend import sub_accounts

        return sub_accounts.effective_user_id(db, int(user_id))

    def family_user_ids(self, db, user_id: int) -> list:
        from backend import sub_accounts

        return sub_accounts.family_user_ids(db, int(user_id))


class _Codes:
    def is_whitelist(self, db, user_id: int) -> bool:
        from backend import codes

        user = _load_user(db, user_id)
        if user is None:
            return False
        return bool(codes.is_whitelist_account(db, user))


class _Governance:
    def is_frozen(self, db, user_id: int) -> bool:
        from backend import governance

        return bool(governance.is_governance_frozen(db, int(user_id)))


class _Users:
    """用户只读摘要（工单等场景取展示名，不给插件整行用户对象）。"""

    def brief(self, db, user_ids) -> dict:
        from backend import models

        ids = [int(u) for u in (user_ids or [])]
        if not ids:
            return {}
        rows = (db.query(models.WebUser)
                .filter(models.WebUser.id.in_(ids)).all())
        return {row.id: {"id": row.id, "username": row.username}
                for row in rows}


class _Tmdb:
    """TMDB 单例转调：钥匙与限流都在核心，插件只拿结果。"""

    def _client(self):
        from backend.emby_server import tmdb

        return tmdb.tmdb_client

    def configured(self) -> bool:
        return bool(self._client().configured)

    def search(self, db, name: str, year: Optional[int] = None,
               kind: str = ""):
        return self._client().search(name, year, kind)

    def search_candidates(self, db, name: str, kind: str, limit: int = 6):
        return self._client().search_candidates(name, kind, limit)

    def seasons(self, db, tmdb_id) -> list:
        data = self._client().details(str(tmdb_id), "series")
        if not data:
            return []
        return data.get("seasons") or []

    def season_episodes(self, db, tmdb_id, season_number: int):
        return self._client().season_episodes(
            str(tmdb_id), int(season_number))

    def image_base(self, db=None) -> str:
        from backend.emby_server import tmdb

        return tmdb.image_base(db)


class _Library:
    """库内条目只读：口径与核心现有在库判定一致（下架/隐藏不算）。"""

    def find_by_tmdb(self, db, tmdb_id):
        """与 api/store_requests.find_library_item 同口径：优先电影/
        剧集主条，没有再退到任意未下架行。"""
        from backend.emby_server import models as em

        key = ("" if tmdb_id is None else str(tmdb_id)).strip()
        if not key:
            return None

        def visible():
            return db.query(em.MediaItem).filter(
                em.MediaItem.tmdb_id == key,
                em.MediaItem.deleted_at.is_(None),
                em.MediaItem.is_hidden == False,  # noqa: E712
            )

        primary = (
            visible()
            .filter(em.MediaItem.item_type.in_(("movie", "series")))
            .order_by(em.MediaItem.merged_into_id.isnot(None),
                      em.MediaItem.id)
            .first()
        )
        if primary is not None:
            return primary
        return visible().order_by(em.MediaItem.id).first()

    def find_by_title(self, db, name: str, item_type: Optional[str] = None,
                      year=None):
        """与 media_seek.library_hit 的片名回退分支同口径（批 3 迁
        移后该分支改走本门面）：片名包含匹配、年份宽容、最新优先。"""
        from sqlalchemy import or_

        from backend.emby_server import models as em

        keyword = (name or "").strip()
        if not keyword or (len(keyword) < 2 and keyword.isascii()):
            return None
        escaped = (keyword.replace("\\", "\\\\")
                   .replace("%", "\\%").replace("_", "\\_"))
        query = db.query(em.MediaItem).filter(
            em.MediaItem.name.ilike(f"%{escaped}%", escape="\\"),
            em.MediaItem.deleted_at.is_(None),
            em.MediaItem.is_hidden == False,  # noqa: E712
        )
        allowed = {"movie": ("movie",), "series": ("series",),
                   "anime": ("series",)}.get(str(item_type or ""))
        if allowed:
            query = query.filter(em.MediaItem.item_type.in_(allowed))
        year_value = None
        try:
            year_value = int(str(year).strip())
        except (TypeError, ValueError):
            year_value = None
        if year_value is not None:
            query = query.filter(or_(
                em.MediaItem.production_year.is_(None),
                em.MediaItem.production_year == year_value,
            ))
        return query.order_by(em.MediaItem.date_added.desc()).first()

    def series_episode_map(self, db, series_id: int) -> dict:
        """实有集 {季号: [集号升序]}（与缺集核算 _actual_episodes
        同口径：可见集行、集号为空不计、已合并行不计）。"""
        from backend.emby_server import models as em

        rows = (
            db.query(em.MediaItem.season_number,
                     em.MediaItem.episode_number)
            .filter(
                em.MediaItem.item_type == "episode",
                em.MediaItem.series_id == int(series_id),
                em.MediaItem.deleted_at.is_(None),
                em.MediaItem.merged_into_id.is_(None),
                em.MediaItem.season_number.isnot(None),
                em.MediaItem.episode_number.isnot(None),
            )
            .all())
        actual: dict = {}
        for sn, en in rows:
            actual.setdefault(int(sn), set()).add(int(en))
        return {sn: sorted(eps) for sn, eps in actual.items()}

    def recent_play_starts(self, db, minutes: int) -> int:
        """近 N 分钟全站起播数（让路判据；读失败按 0，不拦业务）。"""
        from datetime import datetime, timedelta

        from sqlalchemy import func

        from backend.emby_server import models as em

        cutoff = datetime.now() - timedelta(minutes=int(minutes))
        try:
            return int(
                db.query(func.count(em.PlayStartEvent.id))
                .filter(em.PlayStartEvent.created_at >= cutoff)
                .scalar() or 0)
        except Exception:  # noqa: BLE001 — 判据读不到不拦核算
            return 0


class _Servers:
    """外部服务推送通道：凭据只在核心 RemoteServer 配置里。"""

    def push_media_seek(self, db, request_id: int, target: str,
                        link: str = "") -> dict:
        from backend import models

        row = (db.query(models.MovieRequest)
               .filter(models.MovieRequest.id == int(request_id)).first())
        if row is None:
            return {"ok": False,
                    "target": (target or "").strip().lower(),
                    "message": "求片不存在"}
        from backend import servers

        return _run_coro(
            lambda: servers.push_media_seek(db, row, target, link))


class _MpManual:
    """MP 手动通道（批 2 已收编核心 backend.mp_manual，design-4
    S8）：凭据与客户端只在核心服务里，门面只转调；凭据未配或
    MP 调用失败时 mp_manual.MpError 响亮失败，不许静默假成功，
    更不许插件绕道自持凭据。"""

    def media(self, db, tmdb_id):
        from backend import mp_manual

        return mp_manual.media(db, tmdb_id)

    def search_title(self, db, keyword: str):
        from backend import mp_manual

        return mp_manual.search_title(db, keyword)

    def start_download(self, db, media_in, torrent_in):
        from backend import mp_manual

        return mp_manual.start_download(db, media_in, torrent_in)


class _Notify:
    def staff(self, db, title: str, content: str,
              message_type: str = "system",
              related_id: Optional[int] = None) -> int:
        from backend import notifications

        return _run_coro(lambda: notifications.notify_staff_users(
            db, title, content, message_type, related_id))

    def user_event(self, event_type: str, *, user_id: int, title: str,
                   content: str, related_id: Optional[int] = None,
                   from_admin_id: Optional[int] = None,
                   log_ctx: str = "") -> bool:
        from backend import notifications

        return _run_coro(lambda: notifications.notify_admin_event_quiet(
            event_type, log_ctx, user_id=user_id, title=title,
            content=content, related_id=related_id,
            from_admin_id=from_admin_id))


class _Audit:
    def write(self, db, admin, action: str, target_type=None,
              target_id=None, details=None, ip=None) -> None:
        from backend.api.admin_core import _audit

        _audit(db, admin, action, target_type, target_id, details, ip=ip)


class CoreFacade:
    """ctx.core：插件访问核心能力的唯一门面（按插件绑定，仅作
    归属标识；能力本身全是核心单点的无状态转调）。"""

    def __init__(self, plugin_id: str):
        self.plugin_id = plugin_id
        self.entitlements = _Entitlements()
        self.accounts = _Accounts()
        self.codes = _Codes()
        self.governance = _Governance()
        self.users = _Users()
        self.tmdb = _Tmdb()
        self.library = _Library()
        self.servers = _Servers()
        self.mp_manual = _MpManual()
        self.notify = _Notify()
        self.audit = _Audit()
