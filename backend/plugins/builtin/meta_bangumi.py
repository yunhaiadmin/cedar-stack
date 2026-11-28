"""试点插件：元数据来源 Bangumi（aetrix.meta-bangumi）。

迁移自 enrich_worker 对 altmeta.search_bangumi /
fetch_bangumi_characters 的直调：enrich 改走宿主元数据门面
（host.metadata_search/metadata_fetch，source_id="bangumi"），
本插件把 altmeta 的两个函数适配成 provider 契约。禁用本插件后
门面直接返回 None（不调用），Bangumi 兜底自动摘除；豆瓣来源不在
本插件范围（仍走核心直调）。
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

PLUGIN_ID = "aetrix.meta-bangumi"


class BangumiProvider:
    source_id = "bangumi"

    def _interval(self) -> float:
        from backend.database import SessionLocal
        from backend.emby_server import altmeta

        db = SessionLocal()
        try:
            return float(altmeta.min_interval_bangumi(db))
        finally:
            db.close()

    def search(self, title, year=None, kind=""):
        from backend.emby_server import altmeta

        return altmeta.search_bangumi(title, year, kind, self._interval())

    def fetch(self, external_id):
        from backend.emby_server import altmeta

        return altmeta.fetch_bangumi_characters(str(external_id),
                                                self._interval())


def register(ctx):
    ctx.metadata_provider(BangumiProvider())
