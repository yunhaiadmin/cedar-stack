"""TG「更新入库」播报（2026-11-03 站主按竞品「云海 emby 资源更新 bot」
截图格式亲定）：新入库的剧集/电影攒批播报到机器人主群。

消息形态（照截图）：照片＋图注（无可用横幅图时纯文字，配图只挂
第一条），正文先电视剧栏后电影栏，哪栏有货出哪栏；整批超单条
字数上限时分多条顺序发送：

    电视剧更新
    📺绝世战魂 (2024) S02E38
    📺未解之谜：特别呈现 (2023) S02E15-E18

    电影更新
    🎬梦寻苏毗女儿国 (2026)

播报口径（站主/parent 定版）：
- 目标：bot_update_digest_chat_id 填了频道（@用户名或 -100 开头的频道
  ID）就发频道，留空回落 bot_group_ids 第一个群（与观影榜日推 rankpush
  同一份群配置、同一解析口）；发送走 tg_bot.sender 既有通道。
- 攒批：每 bot_update_digest_interval_minutes 分钟一批（默认 30，
  可配 1~1440；设 1 分钟即近实时），无更新不发；不逐条刷屏。
- 只报「用户真能看的」：顶层行已过身份货架判据（identity_gate
  identity_clause 同源口径）才进播报；新集按所属剧的身份判据（clause
  的子行分支本身就是跟随 series）。未认出身份的不报，等认出后再报。
- 防重复：tg_update_digest_sent 小表记已播行 id（电影=顶层行、
  新集=集行），同一条不播两次；逐条发送成功才记该条覆盖的行，
  失败未发的留下批续发。
- 全量展示（2026-11-10 站主亲令「要展示完全」）：电影与剧集组
  全量入选、不设行数上限；正文超 Telegram 单条 4096 字上限时，
  在行边界切成多条顺序发送（不劈行，栏目头跟随其第一行所在条），
  逐条记已播；单组集号行本身超限时按段拆成续行（行头带「（续）」），
  任何情况下不许发出超限正文。
- 失败口径（2026-11-28 毒数据事故后改版）：瞬时失败（超时/网络/
  5xx/429）仍中途停发、已发记表、未发下轮续发；永久失败（400/
  403/404 类 Bad Request、Telegram 回的 ok=false 描述）记死信
  跳过（kind="skipped"，防重复表据此不再重选）并继续发后面的条，
  一条毒数据不许再卡死整批；全批永久失败且一条未发时不记死信、
  按整批失败下轮原样重试（无法排除频道级故障时不丢数据）。
- 存量窗口：只报最近 14 天内入库（date_added）的行。
- 上线基线（首跑种子）：功能上线时已在货架上（已绑定且 14 天内
  入库）的条目先整批记为 baseline 不播报——播报只播上线后新到的，
  不把存量当新闻翻出来刷屏；上线时未绑定的不在种子内，日后认出
  身份仍按上一条口径正常播报。
- 与「管理员新片通知」（notifications 渠道私发管理员）是两回事，
  本模块不碰它、也不由入库事件触发，只按调度攒批。

开关（SystemConfig）：
- bot_update_digest_enabled 总开关，默认开。
- bot_update_digest_interval_minutes 攒批间隔分钟，默认 30（1~1440）。
- bot_update_digest_chat_id 发送目标，默认空=发群；填频道则发频道。
调度标记 bot_update_digest_last_run / _seeded 存 SystemConfig：
last_run 在推送成功（全部发完，或部分成功——至少一条已发、已播行
已记表，剩余下轮自然续上）/空批/种子完成时推进；一条都没发出去
时不推进，下个 tick 整批重试（与 rankpush 同纪律）。

收集口径优化（2026-11-28，C-03）：候选收集改水位线推进，不再每轮
对全表跑「窗口＋身份＋未播」全量评估（生产实测该族查询单次约
1.1 秒、6.3 天累计约 5,800 秒）：
- 水位 bot_update_digest_watermark（时间＋id 双水位）：主轨只查
  「date_added 不早于水位时间 − 5 分钟重叠窗」或「id 大于水位 id」
  的行——新入库行哪怕 date_added 写的是过去时间（补录/转存），
  id 也必然越过水位，不会漏；重叠窗兜底迟到提交的入库行，重复
  靠已播表排除＋身份复判，不重不漏。本轮全部发完（ok）或空批
  （empty）才把水位推进到本轮收集时刻与当时最大 id，部分成功/
  发送失败不推进——下轮同段重查，已播的被已播表排除、未发的
  自然续上（与原续发纪律一致）。
- 副轨补捞：水位缺失（首跑/存量升级）或距上次全量超过
  BACKFILL_INTERVAL_HOURS 时，本轮走全量窗口收集——种子后才认出
  身份的老行靠副轨捞回（最迟一个补捞间隔），不重不漏不变。
- 「未播过」判定由 NOT IN 子查询改 NOT EXISTS 相关子查询（走
  已播表 item_id 唯一索引逐行探查，不再每轮把整张已播表拖进
  计划）；电影侧原 count 查询的结果无人使用，一并去掉。

已播记录保留期清理：tg_update_digest_sent 只增不减，调度 tick 上
低频（24 小时一轮）顺手把 sent_at 超过保留期（90 天，远大于 14 天
去重回看窗口，删界不侵入窗口内行）的行分批删掉（每批 ≤10,000
行、单轮批数有上限），清理失败只记日志、不影响播报主流程。
"""
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta

from sqlalchemy import exists, func, insert, literal, or_, select

from backend import models
from backend.emby_server import identity_gate, image_store
from backend.emby_server import models as em
from backend.integrations import store
from backend.tg_bot import layout, rankpush, sender

logger = logging.getLogger(__name__)

ENABLED_KEY = "bot_update_digest_enabled"
INTERVAL_KEY = "bot_update_digest_interval_minutes"
TARGET_KEY = "bot_update_digest_chat_id"
LAST_RUN_KEY = "bot_update_digest_last_run"
SEEDED_KEY = "bot_update_digest_seeded"
PRUNE_LAST_RUN_KEY = "bot_update_digest_prune_last_run"
WATERMARK_KEY = "bot_update_digest_watermark"
BACKFILL_LAST_RUN_KEY = "bot_update_digest_backfill_last_run"

DEFAULT_INTERVAL_MINUTES = 30
WINDOW_DAYS = 14
#: 已播记录保留天数：去重只回看近 WINDOW_DAYS 天入库的行，90 天远
#: 大于窗口、留足余量，删界绝不侵入窗口内行。
RETENTION_DAYS = 90
#: 保留期清理批大小与单轮批数上限：小批删、行锁范围小，不吵主链路。
PRUNE_BATCH_SIZE = 10000
PRUNE_MAX_BATCHES = 10
#: 保留期清理节律：调度 tick 上最多 24 小时跑一轮。
PRUNE_INTERVAL_HOURS = 24
#: Telegram 单条消息正文上限（字符）：整批超此限按行边界分条发送。
MESSAGE_LIMIT = 4096
#: 行单元打包预留：栏目头（6 字）＋分隔符＋续行标记，宁可少装一段。
_UNIT_SAFETY_MARGIN = 16
_EPISODE_FETCH_CAP = 20000
#: 水位主轨的重叠窗（分钟）：水位之前的这一小段每轮重查，兜底在
#: 水位推进时刻已写库但收集快照未见的迟到入库行；重查行靠已播表
#: 排除＋身份复判去重，成本与窗内入库量成正比（分钟级，很小）。
WATERMARK_OVERLAP_MINUTES = 5
#: 副轨全量补捞间隔（小时）：种子后才认出身份的老行靠它捞回。
BACKFILL_INTERVAL_HOURS = 1


def _cfg(db, key: str, default: str = "") -> str:
    try:
        return str(store.read_value(db, key, default) or "").strip()
    except Exception:
        logger.exception("updatedigest 配置读取失败 key=%s", key)
        return default


def target_chat_id(db):
    """播报发送目标：bot_update_digest_chat_id 填了（频道 @用户名或
    -100 开头的频道 ID）就原样用它发频道；留空回落 bot_group_ids
    第一个群（rankpush.target_group_id 同一解析口）。"""
    raw = _cfg(db, TARGET_KEY, "")
    if raw:
        return raw
    return rankpush.target_group_id(db)


def digest_enabled(db) -> bool:
    return _cfg(db, ENABLED_KEY, "true").lower() not in ("0", "false", "off", "no")


def interval_minutes(db) -> int:
    try:
        value = int(_cfg(db, INTERVAL_KEY, str(DEFAULT_INTERVAL_MINUTES)))
    except ValueError:
        value = DEFAULT_INTERVAL_MINUTES
    return max(1, min(1440, value))


def _base_conditions(window_start: datetime, extra_cond=None) -> list:
    """候选行公共条件：近窗口内入库、未软删、未隐藏、非合并副本、未播报过。

    ``extra_cond`` 是水位主轨的附加下界条件（None = 全量窗口，副轨
    补捞/种子）。「未播过」用 NOT EXISTS 相关子查询：走已播表
    item_id 唯一索引逐行探查，不再用 NOT IN 把整张已播表拖进
    计划（C-03）。"""
    conds = [
        em.MediaItem.deleted_at.is_(None),
        em.MediaItem.is_hidden == False,  # noqa: E712  # PA-011
        em.MediaItem.merged_into_id.is_(None),
        em.MediaItem.date_added.isnot(None),
        em.MediaItem.date_added >= window_start,
        ~exists().where(models.TgUpdateDigestSent.item_id == em.MediaItem.id),
        identity_gate.identity_clause(),
    ]
    if extra_cond is not None:
        conds.append(extra_cond)
    return conds


def _seed_baseline(db, now: datetime) -> int:
    """首跑基线：把当前已达标（已绑定＋窗口内）的电影/集行整批记为
    baseline 不播报。INSERT..SELECT 在库内完成，不逐行过 Python；
    未绑定的行不在种子内，日后绑定仍会被正常选中播报。"""
    window_start = now - timedelta(days=WINDOW_DAYS)
    total = 0
    for item_type in ("movie", "episode"):
        stmt = insert(models.TgUpdateDigestSent).from_select(
            ["item_id", "kind", "sent_at"],
            select(
                em.MediaItem.id, literal("baseline"), literal(now)
            ).where(
                em.MediaItem.item_type == item_type,
                *_base_conditions(window_start),
            ),
        )
        result = db.execute(stmt)
        total += int(result.rowcount or 0)
    store.write_values(db, {SEEDED_KEY: "1"})
    db.commit()
    logger.info("updatedigest 基线种子完成：%s 行", total)
    return total


def _collect_movies(db, window_start: datetime, extra_cond=None):
    """本批电影候选：返回 (总数, 全部行)。全量展示口径不设行数
    上限，按入库先后 FIFO；正文过长由发送层分条，不在此截断。
    总数即行数（原先单跑一条 count 查询、结果无人使用，C-03 去掉）。"""
    conds = [em.MediaItem.item_type == "movie",
             *_base_conditions(window_start, extra_cond)]
    rows = (
        db.query(em.MediaItem)
        .filter(*conds)
        .order_by(em.MediaItem.date_added.asc(), em.MediaItem.id.asc())
        .all()
    )
    return len(rows), rows


def _resolve_series_map(db, episodes) -> dict[int, object]:
    """批量解析集行所属 series 行（series_id 直指，或经季行 parent 转指）。"""
    wanted: set[int] = set()
    parent_ids: set[int] = set()
    for ep in episodes:
        if ep.series_id:
            wanted.add(int(ep.series_id))
        elif ep.parent_id:
            parent_ids.add(int(ep.parent_id))
    parents: dict[int, object] = {}
    if parent_ids:
        parents = {
            int(p.id): p
            for p in db.query(em.MediaItem).filter(em.MediaItem.id.in_(parent_ids)).all()
        }
    for ep in episodes:
        if not ep.series_id and ep.parent_id:
            parent = parents.get(int(ep.parent_id))
            if parent is not None and parent.series_id:
                wanted.add(int(parent.series_id))
    if not wanted:
        return {}
    return {
        int(s.id): s
        for s in db.query(em.MediaItem).filter(em.MediaItem.id.in_(wanted)).all()
    }


def _episode_season(db, ep, parents_cache: dict) -> int | None:
    """集行季号：自身列优先，缺失时取父季行的季号。"""
    if ep.season_number is not None:
        return int(ep.season_number)
    if ep.parent_id:
        parent = parents_cache.get(int(ep.parent_id))
        if parent is None:
            parent = (
                db.query(em.MediaItem).filter(em.MediaItem.id == int(ep.parent_id)).first()
            )
            if parent is not None:
                parents_cache[int(ep.parent_id)] = parent
        if parent is not None and parent.season_number is not None:
            return int(parent.season_number)
    return None


def _collect_episode_groups(db, window_start: datetime, extra_cond=None):
    """本批新集候选，按（剧，季）分组。返回 (总组数, 全部组)。

    每组：{"series": series 行, "season": int, "episodes": [集行...],
    "first_added": 组内最早入库时间}。集号缺失/剧或季解析不出的集行
    本批跳过（不记已播，补齐后仍可入选）。identity_clause 的子行分支
    已保证「集跟随所属剧的身份判据」。取数保留 _EPISODE_FETCH_CAP
    安全帽（防极端积压一次全捞爆内存）：真命中帽时记一条 warning，
    帽外集行未记已播、下批自然续上。
    """
    conds = [em.MediaItem.item_type == "episode",
             *_base_conditions(window_start, extra_cond)]
    rows = (
        db.query(em.MediaItem)
        .filter(*conds)
        .order_by(em.MediaItem.date_added.asc(), em.MediaItem.id.asc())
        .limit(_EPISODE_FETCH_CAP)
        .all()
    )
    if len(rows) >= _EPISODE_FETCH_CAP:
        logger.warning(
            "updatedigest 新集取数命中安全帽 %s 行，本批之后的集顺延下批",
            _EPISODE_FETCH_CAP,
        )
    if not rows:
        return 0, []
    series_map = _resolve_series_map(db, rows)
    parents_cache: dict[int, object] = {}
    groups: dict[tuple[int, int], dict] = {}
    for ep in rows:
        if ep.episode_number is None:
            continue
        series_id = ep.series_id
        if not series_id and ep.parent_id:
            parent = parents_cache.get(int(ep.parent_id)) or (
                db.query(em.MediaItem).filter(em.MediaItem.id == int(ep.parent_id)).first()
            )
            if parent is not None:
                parents_cache[int(ep.parent_id)] = parent
                series_id = parent.series_id
        series = series_map.get(int(series_id)) if series_id else None
        if series is None:
            continue
        season = _episode_season(db, ep, parents_cache)
        if season is None:
            continue
        key = (int(series.id), season)
        group = groups.get(key)
        if group is None:
            group = groups[key] = {
                "series": series,
                "season": season,
                "episodes": [],
                "first_added": ep.date_added,
            }
        group["episodes"].append(ep)
        if ep.date_added and (group["first_added"] is None or ep.date_added < group["first_added"]):
            group["first_added"] = ep.date_added
    ordered = sorted(
        groups.values(),
        key=lambda g: (g["first_added"] or datetime.min, int(g["series"].id)),
    )
    return len(ordered), ordered


def _title_with_year(item) -> str:
    name = (getattr(item, "name", None) or "").strip()
    year = getattr(item, "production_year", None)
    return f"{name} ({year})" if year else name


def format_movie_line(item) -> str:
    return f"🎬{_title_with_year(item)}"


def _episode_segment_parts(numbers: list[int]) -> list[str]:
    """集号列表 → 连续段字符串列表：[15,16,17,18] → ["E15-E18"]；
    [15,16,18] → ["E15-E16", "E18"]。"""
    nums = sorted(set(int(n) for n in numbers))
    if not nums:
        return []
    segments: list[tuple[int, int]] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
            continue
        segments.append((start, prev))
        start = prev = n
    segments.append((start, prev))
    return [
        f"E{a:02d}" if a == b else f"E{a:02d}-E{b:02d}" for a, b in segments
    ]


def _episode_segments(numbers: list[int]) -> str:
    """集号列表 → 连续段拼写：[15,16,17,18] → E15-E18；[7] → E07；
    [15,16,18] → E15-E16、E18（首段后以「、」连接）。"""
    return "、".join(_episode_segment_parts(numbers))


def _episode_group_units(group, *, first_group: bool) -> list[dict]:
    """一个剧集组拆成若干行单元：单组集号行超单条上限时按段打包续行。

    行头：首行 ``📺名 (年份) Sxx``，续行行头带「（续）」；第一组的
    首行前面挂「电视剧更新」栏目头。每个单元只覆盖它自己的集子集
    （记已播按单元走，不重不漏）。单段本身远小于上限，不会一行装不下。
    """
    series = group["series"]
    header = f"📺{_title_with_year(series)} S{int(group['season']):02d}"
    numbers = sorted(set(int(ep.episode_number) for ep in group["episodes"]))
    if not numbers:
        return []
    runs: list[tuple[int, int]] = []
    start = prev = numbers[0]
    for n in numbers[1:]:
        if n == prev + 1:
            prev = n
            continue
        runs.append((start, prev))
        start = prev = n
    runs.append((start, prev))
    parts = _episode_segment_parts(numbers)
    episodes = sorted(group["episodes"], key=lambda ep: int(ep.episode_number))
    units: list[dict] = []
    batch: list[tuple[tuple[int, int], str]] = []
    batch_len = 0

    def flush(first: bool) -> None:
        nonlocal batch, batch_len
        if not batch:
            return
        head = header if first else header + "（续）"
        prefix = "电视剧更新\n" if (first_group and first) else ""
        text = prefix + head + "、".join(part for _, part in batch)
        subset = [
            ep for ep in episodes
            if any(a <= int(ep.episode_number) <= b for (a, b), _ in batch)
        ]
        units.append({
            "text": text,
            "section": "tv",
            "starts_section": first_group and first,
            "movies": [],
            "tv_groups": [{**group, "episodes": subset}],
        })
        batch, batch_len = [], 0

    for run, part in zip(runs, parts):
        cont = bool(units)  # 已出过单元 → 当前包是续行，行头多「（续）」
        head_len = len(header) + (3 if cont else 0)
        budget = MESSAGE_LIMIT - head_len - _UNIT_SAFETY_MARGIN
        add = len(part) + (1 if batch else 0)  # 「、」分隔
        if batch and batch_len + add > budget:
            flush(first=not units)
        batch.append((run, part))
        batch_len += add
    flush(first=not units)
    return units


def format_episode_line(group) -> str:
    series = group["series"]
    numbers = [int(ep.episode_number) for ep in group["episodes"]]
    return (
        f"📺{_title_with_year(series)} "
        f"S{int(group['season']):02d}{_episode_segments(numbers)}"
    )


def build_message(tv_groups, movie_rows) -> str:
    """组装整批正文（一口气形态）：先电视剧栏、后电影栏，空栏不出。
    全量展示、无截断尾行；实际发送按 build_message_chunks 分条。"""
    sections: list[str] = []
    if tv_groups:
        lines = ["电视剧更新"]
        lines.extend(format_episode_line(g) for g in tv_groups)
        sections.append("\n".join(lines))
    if movie_rows:
        lines = ["电影更新"]
        lines.extend(format_movie_line(m) for m in movie_rows)
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def _build_units(tv_groups, movie_rows) -> list[dict]:
    """正文行单元：每行一个不可分单元，栏目头与其第一行焊在一起。

    unit: {text, section, starts_section, movies, tv_groups}；movies /
    tv_groups 是该行覆盖的条目（记已播用）。
    """
    units: list[dict] = []
    for i, group in enumerate(tv_groups):
        units.extend(_episode_group_units(group, first_group=(i == 0)))
    for i, item in enumerate(movie_rows):
        prefix = "电影更新\n" if i == 0 else ""
        units.append({
            "text": prefix + format_movie_line(item),
            "section": "movie",
            "starts_section": i == 0,
            "movies": [item],
            "tv_groups": [],
        })
    return units


def _split_overlong_unit(unit: dict, limit: int = MESSAGE_LIMIT) -> list[dict]:
    """兜底：单行仍超限时按字符硬切（只应发生在病态长标题行），
    覆盖归属记在最后一切上（整行发完才记已播）。"""
    text = unit["text"]
    if len(text) <= limit:
        return [unit]
    pieces = [text[i:i + limit] for i in range(0, len(text), limit)]
    out: list[dict] = []
    for j, piece in enumerate(pieces):
        last = j == len(pieces) - 1
        out.append({
            **unit,
            "text": piece,
            "starts_section": unit["starts_section"] if j == 0 else False,
            "movies": unit["movies"] if last else [],
            "tv_groups": unit["tv_groups"] if last else [],
        })
    return out


def build_message_chunks(tv_groups, movie_rows,
                         limit: int = MESSAGE_LIMIT) -> list[dict]:
    """整批正文按单条上限切成多条：[{text, movies, tv_groups}...]。

    切分只落在行边界（不劈行）：栏目头跟随其第一行所在条；同栏续行
    以单换行接、换栏以空行接，与 build_message 的一口气形态一致。
    单组集号行超限由 _build_units 预先按段拆成续行；其余病态单行
    由 _split_overlong_unit 硬切兜底——任何情况下不发出超限正文。
    """
    chunks: list[dict] = []
    texts: list[str] = []
    movies: list = []
    groups: list = []
    sections: set[str] = set()
    length = 0

    def flush() -> None:
        nonlocal texts, movies, groups, sections, length
        if texts:
            chunks.append({
                "text": "".join(texts), "movies": movies, "tv_groups": groups,
            })
        texts, movies, groups, sections, length = [], [], [], set(), 0

    units: list[dict] = []
    for unit in _build_units(tv_groups, movie_rows):
        units.extend(_split_overlong_unit(unit))
    for unit in units:
        sep = ""
        if texts:
            sep = "\n\n" if (
                unit["starts_section"] and unit["section"] not in sections
            ) else "\n"
        if texts and length + len(sep) + len(unit["text"]) > limit:
            flush()
            sep = ""
        if sep:
            texts.append(sep)
            length += len(sep)
        texts.append(unit["text"])
        length += len(unit["text"])
        movies.extend(unit["movies"])
        groups.extend(unit["tv_groups"])
        sections.add(unit["section"])
    flush()
    return chunks


def _backdrop_file(item) -> str | None:
    """条目横幅图 → 本地文件（站内图片口径）：
    backdrop_path 本地文件优先；只有远程 URL 时走 image_store.localize
    落站内内容寻址缓存后再用，绝不把外链直接丢给 Telegram 拉取。"""
    local = getattr(item, "backdrop_path", None)
    if local and not str(local).startswith(("http://", "https://")):
        if os.path.isfile(str(local)):
            return str(local)
    url = getattr(item, "backdrop_image_url", None) or (
        local if local and str(local).startswith(("http://", "https://")) else None
    )
    if url:
        try:
            path = image_store.localize(str(url))
        except Exception:
            logger.exception("updatedigest 横幅图本地化失败 item=%s", getattr(item, "id", "?"))
            path = ""
        if path and os.path.isfile(path):
            return path
    return None


def pick_photo_path(movie_rows, tv_groups) -> str | None:
    """配图：本批一部作品的横幅图，优先电影、其次剧集（取所属剧行）。"""
    for item in list(movie_rows) + [g["series"] for g in tv_groups]:
        path = _backdrop_file(item)
        if path:
            return path
    return None


def _mark_sent(db, movie_rows, tv_groups) -> None:
    for item in movie_rows:
        db.add(models.TgUpdateDigestSent(item_id=int(item.id), kind="movie"))
    for group in tv_groups:
        for ep in group["episodes"]:
            db.add(models.TgUpdateDigestSent(item_id=int(ep.id), kind="episode"))
    db.commit()


def _is_permanent_send_error(err: str | None) -> bool:
    """发送失败是否「重试也注定失败」的永久错：4xx（除 429 限流）或
    Telegram 回的 ok=false 描述。超时/网络/5xx/429 与未知错误一律
    按瞬时错处理（停发、下轮续发，不丢数据）。"""
    if not err:
        return False
    if err.startswith("Telegram API 错误:"):
        return True
    m = re.search(r"HTTP 状态码错误: (\d+)", err)
    if m:
        code = int(m.group(1))
        return 400 <= code < 500 and code != 429
    return False


def _mark_skipped(db, movie_rows, tv_groups) -> None:
    """永久失败的条目记死信（kind="skipped"）：防重复表据此不再重选，
    下轮不再为它热循环；kind 可查、可审计（与 baseline 同一机制）。"""
    for item in movie_rows:
        db.add(models.TgUpdateDigestSent(item_id=int(item.id), kind="skipped"))
    for group in tv_groups:
        for ep in group["episodes"]:
            db.add(models.TgUpdateDigestSent(item_id=int(ep.id), kind="skipped"))
    db.commit()


def _read_dt_cfg(db, key: str) -> datetime | None:
    raw = _cfg(db, key, "")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def _read_watermark(db) -> tuple[datetime, int] | None:
    """水位 = (时间, 当时最大条目 id)；缺失/损坏返回 None（走全量）。"""
    raw = _cfg(db, WATERMARK_KEY, "")
    if not raw:
        return None
    try:
        import json

        data = json.loads(raw)
        return datetime.fromisoformat(str(data["t"])), int(data["id"])
    except (ValueError, KeyError, TypeError):
        return None


def _collect_window(db, now: datetime):
    """本轮收集：决定走水位主轨还是全量副轨，返回 (movie_rows, tv_groups, full)。

    主轨下界（任一命中即查）：date_added 不早于「水位时间 − 重叠窗」，
    或 id 大于水位 id（新插入行哪怕 date_added 是过去时间也不漏）。
    副轨（全量）：水位缺失（首跑/存量升级）或距上次全量已过
    BACKFILL_INTERVAL_HOURS。窗口下界（14 天）两轨都守。"""
    window_start = now - timedelta(days=WINDOW_DAYS)
    watermark = _read_watermark(db)
    backfill_last = _read_dt_cfg(db, BACKFILL_LAST_RUN_KEY)
    full = (
        watermark is None
        or backfill_last is None
        or (now - backfill_last) >= timedelta(hours=BACKFILL_INTERVAL_HOURS)
    )
    extra_cond = None
    if not full:
        wm_time, wm_id = watermark
        since = max(window_start, wm_time - timedelta(minutes=WATERMARK_OVERLAP_MINUTES))
        extra_cond = or_(
            em.MediaItem.date_added >= since,
            em.MediaItem.id > wm_id,
        )
    _movie_total, movie_rows = _collect_movies(db, window_start, extra_cond)
    _tv_total, tv_groups = _collect_episode_groups(db, window_start, extra_cond)
    return movie_rows, tv_groups, full


def _advance_watermark(db, now: datetime, full: bool) -> None:
    """本轮收集已完整覆盖（ok/empty）才推进水位：时间记本轮收集
    时刻、id 记当前最大条目 id；全量轮同时记副轨时间。
    partial/send_failed 不调此函数——水位不动，下轮同段重查续发
    （见模块头 C-03 口径）。"""
    import json

    max_id = int(db.execute(select(func.max(em.MediaItem.id))).scalar() or 0)
    values = {WATERMARK_KEY: json.dumps({"t": now.isoformat(), "id": max_id})}
    if full:
        values[BACKFILL_LAST_RUN_KEY] = now.isoformat()
    store.write_values(db, values)
    db.commit()


def push_digest(db, now: datetime | None = None) -> dict:
    """攒一批并播报。返回 {pushed, reason, movies, tv_groups, text,
    chunks, chunks_sent}（movies / tv_groups 为已实际播出并记表的数）。

    reason: ok / partial / disabled / no_group / empty / seeded /
    send_failed。整批正文按单条上限分条顺序发送、逐条记已播：
    全部发完 → ok；瞬时失败（超时/网络/5xx/429）中途停发，已发条
    记表、未发条不记 → partial（剩余下轮 tick 自然续上）；永久
    失败（400 类 Bad Request）的条记死信跳过、继续发后面的条 →
    partial（skipped 记死信条目数）；一条都没发出去 → send_failed，
    整批不记、下批原样重试。
    配图只挂第一条：有横幅图且第一条文案放得进图注上限才发图，
    发图失败降级第一条纯文字。条间不加人为延时（sender 既有节流）。
    """
    now = now or datetime.now()
    empty = {"pushed": False, "movies": 0, "tv_groups": 0, "text": "",
             "chunks": 0, "chunks_sent": 0}
    if not digest_enabled(db):
        return {**empty, "reason": "disabled"}
    if _cfg(db, SEEDED_KEY, "") != "1":
        seeded = _seed_baseline(db, now)
        return {**empty, "reason": "seeded", "seeded": seeded}
    group_id = target_chat_id(db)
    if group_id is None:
        logger.warning("updatedigest 未配置发送目标（频道未填且 bot_group_ids 为空），跳过播报")
        return {**empty, "reason": "no_group"}
    movie_rows, tv_groups, full_collect = _collect_window(db, now)
    if not movie_rows and not tv_groups:
        _advance_watermark(db, now, full_collect)
        return {**empty, "reason": "empty"}
    text = build_message(tv_groups, movie_rows)
    chunks = build_message_chunks(tv_groups, movie_rows)
    from backend.emby_server import path_alias
    text = path_alias.alias_text_with_db(db, text)
    for _chunk in chunks:
        _chunk["text"] = path_alias.alias_text_with_db(db, _chunk["text"])
    photo_path = pick_photo_path(movie_rows, tv_groups)
    sent_movies = 0
    sent_groups = 0
    chunks_sent = 0
    skipped_items = 0
    failed = False
    failed_transient = False
    pending_failed: list[dict] = []
    for idx, chunk in enumerate(chunks):
        ok, err = False, None
        if idx == 0 and photo_path and layout.caption_fits(chunk["text"]):
            ok, err = sender.send_photo(
                db, group_id, chunk["text"], photo_path=photo_path,
                parse_mode=None,
            )
            if not ok:
                logger.warning("updatedigest 发图失败，降级纯文本：%s", err)
        if not ok:
            ok, err = sender.send_message(
                db, group_id, chunk["text"], parse_mode=None)
        if not ok:
            if _is_permanent_send_error(err):
                # 永久错：先暂记、继续发后面的条；本轮结束时若有条已
                # 发出（频道本身通）再把暂记的记死信；若一条都没发出
                # 则无法排除频道级故障，不记死信、按整批失败重试。
                pending_failed.append(chunk)
                logger.warning(
                    "updatedigest 第 %s/%s 条永久失败，暂记待本轮结束判定：%s",
                    idx + 1, len(chunks), err,
                )
                continue
            logger.warning(
                "updatedigest 第 %s/%s 条发送失败，停发待下轮续发：%s",
                idx + 1, len(chunks), err,
            )
            failed = True
            failed_transient = True
            break
        _mark_sent(db, chunk["movies"], chunk["tv_groups"])
        sent_movies += len(chunk["movies"])
        sent_groups += len(chunk["tv_groups"])
        chunks_sent += 1
    if pending_failed and chunks_sent > 0:
        for chunk in pending_failed:
            _mark_skipped(db, chunk["movies"], chunk["tv_groups"])
            skipped_items += len(chunk["movies"]) + sum(
                len(g["episodes"]) for g in chunk["tv_groups"])
        failed = True
        logger.warning(
            "updatedigest %s/%s 条永久失败已记死信跳过（skipped_items=%s）",
            len(pending_failed), len(chunks), skipped_items,
        )
    if chunks_sent == 0:
        if pending_failed:
            logger.error(
                "updatedigest 整批 %s 条全部永久失败、一条未发，不记死信、"
                "下轮原样重试（疑似频道级故障，请人工核查）",
                len(chunks),
            )
        return {
            **empty, "reason": "send_failed", "text": text,
            "chunks": len(chunks), "skipped": 0,
        }
    logger.info(
        "updatedigest 已播报 group=%s movies=%s tv_groups=%s "
        "chunks=%s/%s photo=%s partial=%s skipped=%s",
        group_id, sent_movies, sent_groups, chunks_sent, len(chunks),
        bool(photo_path), failed, skipped_items,
    )
    if not failed_transient:
        _advance_watermark(db, now, full_collect)
    return {
        "pushed": True,
        "reason": "partial" if failed else "ok",
        "movies": sent_movies, "tv_groups": sent_groups, "text": text,
        "chunks": len(chunks), "chunks_sent": chunks_sent,
        "skipped": skipped_items,
    }


def prune_sent_history(db, now: datetime | None = None) -> int:
    """删 sent_at 超过保留期（RETENTION_DAYS 天）的已播记录，返回
    删除行数。分批删：每批先取 ≤PRUNE_BATCH_SIZE 个 id 再按 id 删、
    逐批 commit，单轮最多 PRUNE_MAX_BATCHES 批（剩余下轮继续），
    行锁范围始终只有一批。去重回看只用近 WINDOW_DAYS 天的行，
    删的全是窗口外老行，不影响防重复口径。"""
    now = now or datetime.now()
    cutoff = now - timedelta(days=RETENTION_DAYS)
    total = 0
    for _ in range(PRUNE_MAX_BATCHES):
        ids = [
            row[0]
            for row in db.query(models.TgUpdateDigestSent.id)
            .filter(models.TgUpdateDigestSent.sent_at < cutoff)
            .order_by(models.TgUpdateDigestSent.id)
            .limit(PRUNE_BATCH_SIZE)
            .all()
        ]
        if not ids:
            break
        deleted = (
            db.query(models.TgUpdateDigestSent)
            .filter(models.TgUpdateDigestSent.id.in_(ids))
            .delete(synchronize_session=False)
        )
        db.commit()
        total += int(deleted or 0)
        if len(ids) < PRUNE_BATCH_SIZE:
            break
    if total:
        logger.info(
            "updatedigest 已播记录保留期清理：删 %s 行（保留 %s 天）",
            total, RETENTION_DAYS,
        )
    return total


def _maybe_prune_sent_history(db, now: datetime) -> list[str]:
    """调度 tick 上的低频清理：距上轮清理 ≥PRUNE_INTERVAL_HOURS
    才跑；失败吞掉记日志（标记不推进，下个 tick 再试），绝不把
    异常带进播报主流程。返回动作列表（没删到行时为空）。"""
    try:
        last_raw = _cfg(db, PRUNE_LAST_RUN_KEY, "")
        if last_raw:
            try:
                last = datetime.fromisoformat(last_raw)
                if (now - last) < timedelta(hours=PRUNE_INTERVAL_HOURS):
                    return []
            except ValueError:
                pass
        deleted = prune_sent_history(db, now)
        store.write_values(db, {PRUNE_LAST_RUN_KEY: now.isoformat()})
        db.commit()
        return [f"digest:pruned:{deleted}"] if deleted else []
    except Exception:
        logger.exception("updatedigest 已播记录保留期清理失败（忽略，下个 tick 再试）")
        try:
            db.rollback()
        except Exception:
            pass
        return []


def run_scheduled_tick(db, now: datetime | None = None) -> list[str]:
    """调度一拍：先顺手做保留期清理（低频、自吞异常），再距上批
    ≥ 间隔才攒批。last_run 在推送成功（ok）、部分成功（partial：
    至少一条已发、已播行已记表，剩余下轮自然续上，不会卡死在同
    一批）、空批、种子完成时推进；一条都没发出去（send_failed）
    不推进，下个 tick 整批重试（与 rankpush 同纪律）。"""
    now = now or datetime.now()
    actions = _maybe_prune_sent_history(db, now)
    if not digest_enabled(db):
        return actions
    last_raw = _cfg(db, LAST_RUN_KEY, "")
    if last_raw:
        try:
            last = datetime.fromisoformat(last_raw)
            if (now - last) < timedelta(minutes=interval_minutes(db)):
                return actions
        except ValueError:
            pass
    res = push_digest(db, now)
    if res["reason"] in ("ok", "partial", "empty", "seeded"):
        store.write_values(db, {LAST_RUN_KEY: now.isoformat()})
        db.commit()
        return actions + [f"digest:{res['reason']}"]
    return actions
