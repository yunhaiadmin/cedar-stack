"""核心后台任务注册表：worker.py 与 main.py 双份硬编码清单合一。

插件体系一期「任务调度器收编」：此前同一批后台循环在 worker.py
main() 第 7 步与 main.py lifespan 里各写一份、注释要求手工保持一致。
现在任务清单只在这里登记一份（名字/上下文/启动器/日志文案），两个
入口按 context 取子集：

- "worker"：独立工人进程（worker.py），跑全集；
- "monolith"：单体进程 lifespan（非 api 角色时），跑与旧 lifespan
  相同的子集（api 角色由独立 worker 进程承担后台任务）。

口径与旧实现逐项对齐：逐任务 try/except 隔离、启动器返回值真才记
started（个别旧块无条件记 started 的，启动器内转成恒真）、成功/
未开启/失败三类日志文案逐字保留（含两入口之间的文案差异，差异
写在 _CONTEXT_LOG_OVERRIDES）。启动器全部懒导入，本模块 import
期零副作用。115 sidecar 预检与 Redis 扫描队列消费不在注册表内
（仍留在 worker.py 原地，顺序不变）。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable, Optional

logger = logging.getLogger(__name__)

CONTEXT_WORKER = "worker"
CONTEXT_MONOLITH = "monolith"


@dataclass
class TaskSpec:
    name: str
    contexts: tuple
    starter: Callable
    #: 启动成功（返回真）时打的日志；None = 不打
    started_log: Optional[str] = None
    #: 启动失败（抛错）时打的日志模板（%s 为异常）；None = 通用文案
    failed_log: Optional[str] = None
    #: 启动器返回假（未开启）时打的日志；None = 不打
    not_started_log: Optional[str] = None
    #: 启动器需要 shutdown_event 参数（worker.py 优雅停机）
    takes_shutdown_event: bool = False


def _start_janitor():
    from backend.emby_server import maintenance
    scan_owner = startup_scan_takeover_in_scheduler_enabled()
    if not scan_owner:
        logger.info("启动扫描收尾三件套已被调度闸关闭"
                    "（STARTUP_SCAN_TAKEOVER_IN_SCHEDULER=0），本进程不接管")
    maintenance.run_startup_maintenance(scan_owner=scan_owner)
    if not janitor_worker_in_scheduler_enabled():
        logger.info("janitor worker 已被调度闸关闭"
                    "（JANITOR_WORKER_IN_SCHEDULER=0），本进程不拉起")
        return False
    return maintenance.start_janitor()


def _start_sa_premint():
    # 旧 main.py lifespan 口径逐字复刻：后台线程、启动延迟与 SA 间
    # 错峰走 env，线程名 sa-premint-startup。
    import threading
    import time

    from backend.emby_server.env_util import env_float

    def _premint_in_bg() -> None:
        try:
            from backend.emby_server import drive_auth
            _delay = env_float("SA_PREMINT_STARTUP_DELAY_SECONDS", 60.0, 0.0)
            _stagger = env_float("SA_PREMINT_STAGGER_SECONDS", 180.0, 0.0)
            time.sleep(_delay)
            drive_auth.premint_tokens(max_workers=2, stagger_seconds=_stagger)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"SA token 预铸失败（可忽略）: {e}")

    _t = threading.Thread(target=_premint_in_bg,
                          name="sa-premint-startup", daemon=True)
    _t.start()
    return True


def _start_enrich():
    from backend.emby_server import enrich_worker
    enrich_worker.start()
    return True  # 旧两处均无条件记 started


def _env_flag(name: str) -> bool:
    """调度闸 env 读法（默认开）：0/false/no/off 为关，其余（含未设）为开。"""
    import os

    return (os.getenv(name, "1") or "1").strip().lower() not in ("0", "false", "no", "off")


def probe_worker_in_scheduler_enabled() -> bool:
    """调度器是否拉起媒体信息探测 worker（PROBE_WORKER_IN_SCHEDULER，默认开）。

    Go 迁移第 3 步切换闸：关＝本进程不再拉起 Python 常驻探测 worker
    （队列改由 Go 工人消费）；总开关 PROBE_ONDEMAND_ENABLED 保持
    开——它还管按需探测入队与状态口径，不随常驻工人切换一起关。
    """
    return _env_flag("PROBE_WORKER_IN_SCHEDULER")


def variant_probe_in_scheduler_enabled() -> bool:
    """调度器是否拉起变体可用性探活工人（VARIANT_PROBE_IN_SCHEDULER，默认开）。

    Go 迁移第 3 步切换闸：关＝本进程不再拉起 Python 探活工人；总开关
    VARIANT_AVAILABILITY_PROBE_ENABLED 不动（Go 工人侧同名再查一层）。
    """
    return _env_flag("VARIANT_PROBE_IN_SCHEDULER")


def episode_still_worker_in_scheduler_enabled() -> bool:
    """调度器是否拉起截图补剧照 worker（EPISODE_STILL_WORKER_IN_SCHEDULER，默认开）。

    Go 迁移第 3 步切换闸：关＝本进程不再拉起 Python 截图补剧照工人
    （缺剧照剧集改由 Go 工人按同一口径补图）；总开关
    episode_still_enabled 不动（Go 工人侧同名再查一层）。
    """
    return _env_flag("EPISODE_STILL_WORKER_IN_SCHEDULER")


def refresh_person_worker_in_scheduler_enabled() -> bool:
    """调度器是否拉起人物刷新 worker（REFRESH_PERSON_WORKER_IN_SCHEDULER，默认开）。

    Go 迁移第 3 步切换闸：关＝本进程不再拉起 Python 人物刷新工人
    （人物去重/补头像改由 Go 工人按同一口径执行）；人物刷新本体
    没有 env 总开关，本闸是它在调度层的唯一停法。
    """
    return _env_flag("REFRESH_PERSON_WORKER_IN_SCHEDULER")


def cover_rotation_worker_in_scheduler_enabled() -> bool:
    """调度器是否拉起封面每日换组 worker（COVER_ROTATION_WORKER_IN_SCHEDULER，默认开）。

    Go 迁移第 3 步切换闸：关＝本进程不再拉起 Python 封面每日换组调度
    线程（到点重拼封面改由 Go 工人按同一口径执行）；封面每日换组调度
    本体没有 env 总开关，本闸是它在调度层的唯一停法。
    """
    return _env_flag("COVER_ROTATION_WORKER_IN_SCHEDULER")


def janitor_worker_in_scheduler_enabled() -> bool:
    """调度器是否拉起 janitor 周期维护线程（JANITOR_WORKER_IN_SCHEDULER，默认开）。

    Go 迁移第 3 步切换闸：关＝本进程不再拉起 Python janitor 周期线程
    （周期清理改由 Go 工人按同一口径执行）；启动维护
    （run_startup_maintenance，含扫描收尾三件套）不在本闸范围，
    关闸时仍照常跑——本闸只停周期线程。
    """
    return _env_flag("JANITOR_WORKER_IN_SCHEDULER")


def scan_queue_consumer_in_scheduler_enabled() -> bool:
    """调度器是否拉起 Redis 扫描队列消费（SCAN_QUEUE_CONSUMER_IN_SCHEDULER，默认开）。

    Go 迁移第 4 步切换闸：关＝worker 进程不再消费 Redis 扫描队列
    （扫描请求改由 Go 工人消费执行）；API 侧入队桥不在本闸范围，
    关闸时照常入队、由 Go 侧接走。
    """
    return _env_flag("SCAN_QUEUE_CONSUMER_IN_SCHEDULER")


def startup_scan_takeover_in_scheduler_enabled() -> bool:
    """启动维护是否接管扫描收尾三件套（STARTUP_SCAN_TAKEOVER_IN_SCHEDULER，默认开）。

    Go 迁移第 4 步切换闸：关＝run_startup_maintenance 以
    scan_owner=False 跑——复位残留标志 / 收尾中断流水 / 自动续扫
    三件套不做（改由 Go 工人按同一口径接管），其余启动维护
    （会话回收、分面回填、缓存巡检等）不在本闸范围、照常跑。
    EA 侧 scan_owner=False 的现状不经本闸、保持不变。
    """
    return _env_flag("STARTUP_SCAN_TAKEOVER_IN_SCHEDULER")


def auto_scan_in_scheduler_enabled() -> bool:
    """调度器是否拉起定时扫描（AUTO_SCAN_IN_SCHEDULER，默认开）。

    Go 迁移第 4 步切换闸：关＝本进程不再拉起 Python 定时扫描调度
    （到点整库扫描改由 Go 工人按同一口径触发）。
    """
    return _env_flag("AUTO_SCAN_IN_SCHEDULER")


def chase_new_in_scheduler_enabled() -> bool:
    """调度器是否拉起追新 watcher（CHASE_NEW_IN_SCHEDULER，默认开）。

    Go 迁移第 4 步切换闸：关＝本进程不再拉起 Python 追新 watcher
    （追新枚举与入队改由 Go 工人按同一口径执行）。
    """
    return _env_flag("CHASE_NEW_IN_SCHEDULER")


def fs_watcher_in_scheduler_enabled() -> bool:
    """调度器是否拉起本机目录实时监听（FS_WATCHER_IN_SCHEDULER，默认开）。

    Go 迁移第 4 步切换闸：关＝本进程不再拉起 Python fs_watcher
    （目录变更监听改由 Go 工人按同一口径执行）；监听本体自带的
    启用判定不动，关闸时连判定都不再走。
    """
    return _env_flag("FS_WATCHER_IN_SCHEDULER")


def dynamic_library_in_scheduler_enabled() -> bool:
    """调度器是否拉起动态媒体库刷新调度（DYNAMIC_LIBRARY_IN_SCHEDULER，默认开）。

    Go 迁移第 4 步切换闸：关＝本进程不再拉起 Python 动态库刷新
    调度（榜单刷新与成员重算改由 Go 工人按同一口径执行）。
    """
    return _env_flag("DYNAMIC_LIBRARY_IN_SCHEDULER")


def reminders_in_scheduler_enabled() -> bool:
    """调度器是否拉起订阅到期提醒调度（REMINDERS_IN_SCHEDULER，默认开）。

    Go 迁移灰度 G10 切换闸：关＝本进程不再拉起 Python 提醒线
    （到期提醒＋券预订清理＋自动续费同一条调度线，改由 Go biz
    任务角色按同一口径执行）；提醒本体的业务配置不动。
    """
    return _env_flag("REMINDERS_IN_SCHEDULER")


def tg_bot_poller_in_scheduler_enabled() -> bool:
    """调度器是否拉起 TG Bot 轮询器（TG_BOT_POLLER_IN_SCHEDULER，默认开）。

    Go 迁移灰度 G10 切换闸：关＝本进程不再拉起 Python TG Bot
    长轮询（改由 Go biz 任务角色接管）；update offset 两边同存
    system_configs.tg_bot_update_offset，切换不断档。本体「未配置
    Bot Token 则跳过」是配置存在性检查、不是停法，不在本闸范围。
    """
    return _env_flag("TG_BOT_POLLER_IN_SCHEDULER")


def plugins_host_in_scheduler_enabled() -> bool:
    """调度器是否拉起插件宿主（PLUGINS_HOST_IN_SCHEDULER，默认开）。

    Go 迁移灰度 G10 切换闸：关＝调度器不再在本进程装配插件宿主
    （内置插件登记/装载/插件调度改由 Go biz 任务角色接管）。
    本闸只管注册表这条启动线；main.py lifespan 在单体进程里的
    bootstrap 调用是另一处装配点（生产 api 角色下 start_tasks
    为假、不起插件调度），不在本闸范围。
    """
    return _env_flag("PLUGINS_HOST_IN_SCHEDULER")


def seek_fulfill_worker_in_scheduler_enabled() -> bool:
    """调度器是否拉起求片到货盯梢 worker（SEEK_FULFILL_WORKER_IN_SCHEDULER，默认开）。

    Go 迁移第 7 步第 0 批双跑关停闸：关＝本进程不再拉起 Python
    求片到货盯梢 worker（到货翻状态改由 Go seeksvc 在扫描队列
    收尾钩子按同一口径执行）。同批另两条双跑线不另设调度闸：
    补全 worker 已有本体总开关 ENRICH_WORKER、缺集核算已有
    MISSING_EPISODES_ENABLED，关停口径以那两个键为准。
    """
    return _env_flag("SEEK_FULFILL_WORKER_IN_SCHEDULER")


def _start_probe():
    if not probe_worker_in_scheduler_enabled():
        logger.info("媒体信息探测 worker 已被调度闸关闭"
                    "（PROBE_WORKER_IN_SCHEDULER=0），本进程不拉起")
        return False
    from backend.emby_server import probe_worker
    return probe_worker.start()


def _start_license():
    from backend import license_client
    return license_client.start()


def _start_subtitle():
    from backend.emby_server import subtitle_scan_worker
    return subtitle_scan_worker.start()


def _start_merge_versions():
    from backend.emby_server import merge_versions_worker
    return merge_versions_worker.start()


def _start_missing_episodes():
    from backend.emby_server import missing_episodes_worker
    return missing_episodes_worker.start()


def _start_mp_episode_fill():
    from backend.emby_server import mp_episode_fill
    return mp_episode_fill.start()


def _start_seek_fulfill():
    if not seek_fulfill_worker_in_scheduler_enabled():
        logger.info("求片到货盯梢 worker 已被调度闸关闭"
                    "（SEEK_FULFILL_WORKER_IN_SCHEDULER=0），本进程不拉起")
        return False
    from backend.emby_server import seek_fulfill_worker
    return seek_fulfill_worker.start()


def _start_refresh_person():
    if not refresh_person_worker_in_scheduler_enabled():
        logger.info("人物刷新 worker 已被调度闸关闭"
                    "（REFRESH_PERSON_WORKER_IN_SCHEDULER=0），本进程不拉起")
        return False
    from backend.emby_server import refresh_person_worker
    return refresh_person_worker.start()


def _start_reminders():
    if not reminders_in_scheduler_enabled():
        logger.info("订阅到期提醒调度已被调度闸关闭"
                    "（REMINDERS_IN_SCHEDULER=0），本进程不拉起")
        return False
    from backend import reminders
    return reminders.start_reminder_scheduler()


def _start_system_alerts():
    from backend import system_alerts
    return system_alerts.start_alert_scheduler()


def _start_auto_scan():
    if not auto_scan_in_scheduler_enabled():
        logger.info("定时扫描调度已被调度闸关闭"
                    "（AUTO_SCAN_IN_SCHEDULER=0），本进程不拉起")
        return False
    from backend.emby_server import auto_scan
    return auto_scan.start_auto_scan_scheduler()


def _start_dynamic_library():
    if not dynamic_library_in_scheduler_enabled():
        logger.info("动态媒体库刷新调度已被调度闸关闭"
                    "（DYNAMIC_LIBRARY_IN_SCHEDULER=0），本进程不拉起")
        return False
    from backend.emby_server import dynamic_library
    return dynamic_library.start_dynamic_library_scheduler()


def _start_tg_poller():
    if not tg_bot_poller_in_scheduler_enabled():
        logger.info("TG Bot 轮询器已被调度闸关闭"
                    "（TG_BOT_POLLER_IN_SCHEDULER=0），本进程不拉起")
        return False
    from backend.tg_bot.scheduler import start_tg_bot_poller
    return start_tg_bot_poller()


def _start_change_watcher():
    if not chase_new_in_scheduler_enabled():
        logger.info("追新 watcher 已被调度闸关闭"
                    "（CHASE_NEW_IN_SCHEDULER=0），本进程不拉起")
        return False
    from backend.emby_server import change_watcher
    change_watcher.start_chase_new_watcher()
    return True  # 旧两处均无条件记 started


def _start_drive_changes():
    from backend.emby_server import drive_changes
    return drive_changes.start()


def _start_pan115_mirror():
    from backend.emby_server import pan115_mirror
    return pan115_mirror.start()


def _start_fs_watcher():
    if not fs_watcher_in_scheduler_enabled():
        logger.info("本机目录实时监听已被调度闸关闭"
                    "（FS_WATCHER_IN_SCHEDULER=0），本进程不拉起")
        return False
    from backend.emby_server import fs_watcher
    return fs_watcher.start_fs_watcher()


def _start_list_projection(shutdown_event=None):
    from backend.emby_server import list_projection
    return list_projection.start_projection_worker(shutdown_event)


def _start_item_sort_projection(shutdown_event=None):
    from backend.emby_server import item_sort_projection
    return item_sort_projection.start_sort_projection_worker(shutdown_event)


def _start_variant_availability(shutdown_event=None):
    if not variant_probe_in_scheduler_enabled():
        logger.info("变体可用性探活工人已被调度闸关闭"
                    "（VARIANT_PROBE_IN_SCHEDULER=0），本进程不拉起")
        return False
    from backend.emby_server import variant_availability
    return variant_availability.start_probe_worker(shutdown_event)


def _start_drive_cred_maintenance(shutdown_event=None):
    from backend.emby_server import drive_oauth
    return drive_oauth.start_drive_cred_maintenance_worker(shutdown_event)


def _start_cover_mirror():
    from backend.emby_server import cover_mirror
    cover_mirror.start_mirror_daemon()
    return True  # 旧块无条件记 started


def _start_transfer_variant():
    from backend.emby_server import transfer_variant
    transfer_variant.start_transfer_daemon()
    return True  # 旧块无条件记 started


def _start_episode_still():
    if not episode_still_worker_in_scheduler_enabled():
        logger.info("截图补剧照 worker 已被调度闸关闭"
                    "（EPISODE_STILL_WORKER_IN_SCHEDULER=0），本进程不拉起")
        return False
    from backend.emby_server import episode_still_worker
    return episode_still_worker.start()


def _start_cover_rotation():
    if not cover_rotation_worker_in_scheduler_enabled():
        logger.info("封面每日换组 worker 已被调度闸关闭"
                    "（COVER_ROTATION_WORKER_IN_SCHEDULER=0），本进程不拉起")
        return False
    from backend.emby_server import cover_rotation
    return cover_rotation.start_cover_rotation_scheduler()


def _start_plugins():
    if not plugins_host_in_scheduler_enabled():
        logger.info("插件宿主已被调度闸关闭"
                    "（PLUGINS_HOST_IN_SCHEDULER=0），本进程不拉起")
        return False
    from backend.plugins.host import host as plugin_host
    plugin_host.bootstrap(start_tasks=True)
    return True


_W = CONTEXT_WORKER
_M = CONTEXT_MONOLITH

#: 任务注册表（顺序 = 两入口历史启动顺序的并集；日志文案默认 worker
#: 口径，monolith 差异见 _CONTEXT_LOG_OVERRIDES）。name 与旧
#: worker.py 的 started 名单逐字一致。
TASK_SPECS = [
    TaskSpec("janitor", (_W, _M), _start_janitor,
             started_log="✅ 维护任务已启动",
             failed_log="启动维护任务失败（可忽略）: %s"),
    TaskSpec("sa_premint", (_M,), _start_sa_premint,
             started_log="SA token 预铸已在后台启动",
             failed_log="启动 SA token 预铸失败（可忽略）: %s"),
    TaskSpec("enrich_worker", (_W, _M), _start_enrich,
             started_log="✅ 后台补全 worker 已启动",
             failed_log="启动补全 worker 失败（可忽略）: %s"),
    TaskSpec("probe_worker", (_W, _M), _start_probe,
             started_log="✅ 媒体信息探测 worker 已启动",
             failed_log="启动按需探测 worker 失败（可忽略）: %s"),
    TaskSpec("license_client", (_W, _M), _start_license,
             started_log="✅ 软件授权校验已启动",
             failed_log="启动软件授权校验失败（可忽略）: %s"),
    TaskSpec("subtitle_scan_worker", (_W,), _start_subtitle,
             started_log="✅ 外挂字幕扫描 worker 已启动",
             failed_log="启动字幕扫描 worker 失败（可忽略）: %s"),
    TaskSpec("merge_versions_worker", (_W,), _start_merge_versions,
             started_log="✅ 多版本合并 worker 已启动",
             failed_log="启动多版本合并 worker 失败（可忽略）: %s"),
    TaskSpec("missing_episodes_worker", (_W,), _start_missing_episodes,
             started_log="✅ 缺集核算 worker 已启动",
             failed_log="启动缺集核算 worker 失败（可忽略）: %s"),
    TaskSpec("mp_episode_fill", (_W,), _start_mp_episode_fill,
             started_log="✅ 缺集补集 worker 已启动",
             failed_log="启动缺集补集 worker 失败（可忽略）: %s"),
    TaskSpec("seek_fulfill_worker", (_W,), _start_seek_fulfill,
             started_log="✅ 求片到货盯梢 worker 已启动",
             failed_log="启动求片到货盯梢 worker 失败（可忽略）: %s"),
    TaskSpec("refresh_person_worker", (_W,), _start_refresh_person,
             started_log="✅ 演员刷新 worker 已启动",
             failed_log="启动演员刷新 worker 失败（可忽略）: %s"),
    TaskSpec("reminders", (_W, _M), _start_reminders,
             started_log="✅ 到期提醒已启动",
             failed_log="启动到期提醒失败（可忽略）: %s"),
    TaskSpec("system_alerts", (_W, _M), _start_system_alerts,
             started_log="✅ 系统告警调度已启动",
             failed_log="启动系统告警调度失败（可忽略）: %s"),
    TaskSpec("auto_scan", (_W, _M), _start_auto_scan,
             started_log="✅ 定时扫描已启动",
             failed_log="启动定时扫描失败（可忽略）: %s"),
    TaskSpec("dynamic_library", (_W, _M), _start_dynamic_library,
             started_log="✅ 动态媒体库刷新调度已启动",
             failed_log="启动动态媒体库调度失败（可忽略）: %s"),
    TaskSpec("tg_bot_poller", (_W,), _start_tg_poller,
             started_log="✅ TG Bot 轮询器已启动",
             failed_log="启动 TG Bot 轮询器失败（可忽略）: %s"),
    TaskSpec("change_watcher", (_W, _M), _start_change_watcher,
             started_log="✅ 追新已启动",
             failed_log="启动追新失败（可忽略）: %s"),
    TaskSpec("drive_changes", (_W,), _start_drive_changes,
             started_log="✅ Drive 增量发现已启动",
             failed_log="启动 Drive 增量发现失败（可忽略）: %s"),
    TaskSpec("pan115_mirror", (_W,), _start_pan115_mirror,
             started_log="✅ 115 增量镜像已启动",
             failed_log="启动 115 增量镜像失败（可忽略）: %s"),
    TaskSpec("fs_watcher", (_W, _M), _start_fs_watcher,
             started_log="✅ 本机目录实时监听已启动",
             failed_log="启动目录监听失败（已降级为定时扫描）: %s",
             not_started_log="本机目录实时监听未启用，已降级为定时扫描"),
    TaskSpec("list_projection", (_W,), _start_list_projection,
             started_log="✅ 媒体库列表投影重建工人已启动",
             failed_log="启动媒体库列表投影重建工人失败（可忽略）: %s",
             not_started_log="媒体库列表投影未开启，重建工人不启动",
             takes_shutdown_event=True),
    TaskSpec("item_sort_projection", (_W,), _start_item_sort_projection,
             started_log="✅ 条目排序投影重建工人已启动",
             failed_log="启动条目排序投影重建工人失败（可忽略）: %s",
             not_started_log="条目排序投影未开启，重建工人不启动",
             takes_shutdown_event=True),
    TaskSpec("variant_availability_probe", (_W,), _start_variant_availability,
             started_log="✅ 变体可用性探活工人已启动",
             failed_log="启动变体可用性探活工人失败（可忽略）: %s",
             not_started_log="变体可用性探活未开启，探活工人不启动",
             takes_shutdown_event=True),
    TaskSpec("drive_cred_maintenance", (_W,), _start_drive_cred_maintenance,
             started_log="✅ Drive 用户凭据维护工人已启动",
             failed_log="启动 Drive 凭据维护工人失败（可忽略）: %s",
             not_started_log="Drive 用户凭据维护未开启，维护工人不启动",
             takes_shutdown_event=True),
    TaskSpec("cover_mirror", (_W,), _start_cover_mirror,
             started_log="✅ 图床镜像工人已启动（总开关关时空转）",
             failed_log="启动图床镜像工人失败（可忽略）: %s"),
    TaskSpec("transfer_variant", (_W,), _start_transfer_variant,
             started_log="✅ 转存变体守护已启动（总闸关时空转不发请求）",
             failed_log="启动转存变体守护失败（可忽略）: %s"),
    TaskSpec("episode_still_worker", (_W,), _start_episode_still,
             started_log="✅ 截图补剧照 worker 已启动",
             failed_log="启动截图补剧照 worker 失败（可忽略）: %s"),
    TaskSpec("plugins_host", (_W,), _start_plugins),
    TaskSpec("cover_daily_rotation", (_W, _M), _start_cover_rotation,
             started_log="✅ 封面每日换组调度已启动",
             failed_log="启动封面每日换组调度失败（可忽略）: %s"),
]

#: monolith（main.py lifespan）与 worker 文案不同处：
#: {name: {context: (started_log, failed_log, not_started_log)}}；
#: 元组元素 None = 沿用默认，"" = 该上下文不打这条日志，字符串 = 用它。
_CONTEXT_LOG_OVERRIDES = {
    "janitor": {_M: (None, "启动维护失败（可忽略）: %s", None)},
    "enrich_worker": {_M: ("后台补全 worker 已启动（分层扫描 L2/L3）",
                           None, None)},
    "probe_worker": {_M: ("媒体信息探测 worker 已启动",
                          "启动探测 worker 失败（可忽略）: %s", None)},
    "license_client": {_M: ("", None, None)},
    "reminders": {_M: ("", None, None)},
    "system_alerts": {_M: ("", "启动系统告警检查失败（可忽略）: %s", None)},
    "auto_scan": {_M: ("", "启动定时扫描调度失败（可忽略）: %s", None)},
    "dynamic_library": {_M: ("", None, None)},
    "cover_daily_rotation": {_M: ("", None, None)},
    "change_watcher": {_M: ("", "启动追新线程失败（可忽略）: %s", None)},
    "fs_watcher": {_M: ("本机目录实时监听已启动（新片入库会自动触发增量扫描）",
                        None, None)},
}


def _pick_log(default, override_value):
    if override_value is None:
        return default
    if override_value == "":
        return None
    return override_value


def task_names(context: str) -> list:
    return [spec.name for spec in TASK_SPECS if context in spec.contexts]


def start_background_tasks(context: str, shutdown_event=None,
                           log=None) -> list:
    """按 context 启动注册表子集，返回成功启动的任务名列表。

    逐任务隔离：单个启动器抛错只记日志、不影响其余任务（与旧两处
    硬编码清单的 try/except 口径一致）。
    """
    log = log or logger
    started: list = []
    for spec in TASK_SPECS:
        if context not in spec.contexts:
            continue
        started_log, failed_log = spec.started_log, spec.failed_log
        not_started_log = spec.not_started_log
        override = _CONTEXT_LOG_OVERRIDES.get(spec.name, {}).get(context)
        if override is not None:
            o_started, o_failed, o_not = override
            started_log = _pick_log(started_log, o_started)
            failed_log = _pick_log(failed_log, o_failed)
            not_started_log = _pick_log(not_started_log, o_not)
        try:
            if spec.takes_shutdown_event:
                ok = spec.starter(shutdown_event)
            else:
                ok = spec.starter()
        except Exception as exc:  # noqa: BLE001 — 单任务失败不拖累其余
            if failed_log:
                log.warning(failed_log, exc)
            else:
                log.warning("后台任务启动失败 %s: %s", spec.name, exc)
            continue
        if ok:
            started.append(spec.name)
            if started_log:
                log.info(started_log)
        elif not_started_log:
            log.info(not_started_log)
    return started
