"""内置（官方）插件清单。

只放清单 dict 与模块路径字符串：模块一律懒加载，避免插件体系在
import 期与 tg_bot / emby_server 等模块形成环。试点插件模块顶层只
import 标准库，业务导入全部在 register/处理函数内懒做。
"""
from __future__ import annotations

import importlib

_ENTRIES = [
    {
        "manifest": {
            "id": "aetrix.proactive-notify",
            "name": "TG 主动播报",
            "version": "1.0.0",
            "core_api": ">=1.0 <2.0",
            "runtime": "inprocess",
            "description": "求片到货与转存终态的 TG 私聊播报：订阅到货/转存"
                           "事件入队，后台定时冲刷发送（试点迁移自 tg_bot.proactive）。",
            "author": "Aetrix",
            "capabilities": ["routes", "events", "tasks"],
            "permissions": ["events:seek.fulfilled", "events:transfer.terminal",
                            "notify:telegram"],
            "config_spec": [],
            "default_enabled": True,
        },
        "module": "backend.plugins.builtin.proactive_notify",
    },
    {
        "manifest": {
            "id": "aetrix.tg-rankpush",
            "name": "TG 榜单推送",
            "version": "1.0.0",
            "core_api": ">=1.0 <2.0",
            "runtime": "inprocess",
            "description": "TG 群观影榜与播放榜的定时推送（试点迁移自 "
                           "tg_bot.scheduler 的两个独立调度线程）。",
            "author": "Aetrix",
            "capabilities": ["routes", "tasks"],
            "permissions": ["notify:telegram"],
            "config_spec": [],
            "default_enabled": True,
        },
        "module": "backend.plugins.builtin.tg_rankpush",
    },
    {
        "manifest": {
            "id": "aetrix.tg-updatedigest",
            "name": "TG 更新简报",
            "version": "1.0.0",
            "core_api": ">=1.0 <2.0",
            "runtime": "inprocess",
            "description": "TG 追更简报的定时推送（试点迁移自 tg_bot.scheduler）。",
            "author": "Aetrix",
            "capabilities": ["routes", "tasks"],
            "permissions": ["notify:telegram"],
            "config_spec": [],
            "default_enabled": True,
        },
        "module": "backend.plugins.builtin.tg_updatedigest",
    },
    {
        "manifest": {
            "id": "aetrix.meta-bangumi",
            "name": "元数据来源 · Bangumi",
            "version": "1.0.0",
            "core_api": ">=1.0 <2.0",
            "runtime": "inprocess",
            "description": "演员补全的 Bangumi 备用来源（试点迁移自 enrich_worker "
                           "对 altmeta 的直调，改走元数据契约门面）。",
            "author": "Aetrix",
            "capabilities": ["metadata"],
            "permissions": ["network:bangumi"],
            "config_spec": [],
            "default_enabled": True,
        },
        "module": "backend.plugins.builtin.meta_bangumi",
    },
    {
        "manifest": {
            "id": "aetrix.tickets",
            "name": "工单",
            "version": "1.0.0",
            "core_api": ">=1.1 <2.0",
            "runtime": "inprocess",
            "description": "用户反馈工单整套（提单/回复/关单与管理端处理），"
                           "插件化批 1 自 core 的 user/admin 路由迁入；"
                           "业务表 tickets / ticket_messages 原地不动。",
            "author": "Aetrix",
            "capabilities": ["routes", "events"],
            "permissions": ["events:ticket.created",
                            "events:ticket.replied", "notify:staff",
                            "notify:user", "core:users.read",
                            "core:audit"],
            "config_spec": [],
            "data_scope": ["tickets", "ticket_messages"],
            "default_enabled": True,
        },
        "module": "backend.plugins.builtin.tickets",
    },
]

BUILTIN_MANIFESTS = _ENTRIES


def _load_module(path: str):
    return importlib.import_module(path)


BUILTIN_MODULES = {
    entry["manifest"]["id"]: (lambda p=entry["module"]: _load_module(p))
    for entry in _ENTRIES
}
