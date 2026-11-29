"""截图补剧照（NovaEmby 借鉴 3，2026-11-29 用户亲点「都做」）。

剧集的单集完全没有图时，后台最低优先级从视频里截一帧补作 Primary
图，补齐长尾无图条目。用户点选时连代价口径一起定的死限量，一条
不许破：

- **只补完全无图**：只碰 ``item_type='episode'`` 且四图字段
  （poster_path / primary_image_url / backdrop_path /
  backdrop_image_url）全空的条目；任一有图永不碰；
  ``metadata_locked`` 的条目也不碰（手动成果优先，自动不插手，
  与 enrich 抢单同口径）。
- **每集最多一帧**：截帧位置取时长约 1/3 处（避片头片尾与黑场）；
  首帧近黑时只许在同一轮内换 1/2 处再截一次，最终只落一帧；
  两处都近黑视为失败，不落黑图。
- **读流有界**：输入解析复用探测管线 ``media_probe.resolve_probe_input``
  （挂载走 provider 解析、与探测同一条读路，不另起第二套）；ffmpeg
  带 ``-probesize`` / ``-analyzeduration`` 上限与子进程超时
  （配置项），输入侧 seek 直达目标帧，只读解码这一帧需要的数据，
  **绝不整文件下载到本地**。
- **后台纪律**：独立守护线程＋进程内信号量限并发（默认 1）；每条
  截帧前查 ``foreground_activity``，前台有人在用就整轮停手让路；
  任务注册进 ``background_tasks`` 统一注册表（仅 worker 上下文）。
- **失败不重试轰炸**：每条最多尝试 2 次（首试＋1 次重试），重试
  必须隔日；两次都败记 ``given_up`` 永久放弃。尝试台账落
  ``emby_episode_still_attempts`` 表（新建表走 create_all）。
- **每晚上限**：``episode_still_nightly_limit``（默认 100）按本地
  日期统计当日已尝试数，达上限停手；总开关
  ``episode_still_enabled`` 默认开。

落图走现行本地图床：字节写入 ``image_store.image_dir()`` 的分片
布局，条目 ``poster_path`` 指过去，并置 ``primary_image_source``
为 ``"screenshot"`` 以便将来区分来源（与库封面 render/uploaded
的来源标记同一路数）。真实剧照日后由刮削补到时，
``primary_image_url`` 与出图链的优先级在读侧处理，本 worker 只
填空、不覆盖。
"""
from __future__ import annotations

import hashlib
import io
import logging
import os
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime

from sqlalchemy import and_, func, or_

from backend.database import SessionLocal
from backend.emby_server import blurhash_util, foreground_activity, image_store
from backend.emby_server import media_probe
from backend.emby_server import models as em
from backend.emby_server.env_util import env_int
from backend.integrations import store as _store

logger = logging.getLogger(__name__)

#: 与 subtitles.py 同口径的 ffmpeg 路径（env 可覆盖）。
FFMPEG = os.getenv("EMBY_FFMPEG_PATH", "ffmpeg")

# ---------------------------------------------------------------------------
# 配置（SystemConfig 家族 episode_still，config_schema 登记；热读、代码默认兜底）
# ---------------------------------------------------------------------------
KEY_ENABLED = "episode_still_enabled"
KEY_NIGHTLY_LIMIT = "episode_still_nightly_limit"
KEY_TIMEOUT_SEC = "episode_still_timeout_sec"
KEY_PROBE_MB = "episode_still_probe_mb"
KEY_CONCURRENCY = "episode_still_concurrency"

CONFIG_DEFAULTS: dict = {
    KEY_ENABLED: True,        # 总开关：默认开（用户口径）
    KEY_NIGHTLY_LIMIT: 100,   # 每晚（本地日）最多尝试条数
    KEY_TIMEOUT_SEC: 30,      # 单次 ffmpeg 子进程超时（秒）
    KEY_PROBE_MB: 8,          # ffmpeg 探测读量上限（MB，probesize）
    KEY_CONCURRENCY: 1,       # 截帧并发闸（默认 1）
}
#: 读侧再钳一遍（与 config_schema 的范围一致，防脏值绕过保存校验）。
_LIMITS = {
    KEY_NIGHTLY_LIMIT: (0, 2000),
    KEY_TIMEOUT_SEC: (5, 120),
    KEY_PROBE_MB: (1, 50),
    KEY_CONCURRENCY: (1, 2),
}

#: 每条最多尝试次数：首试 + 1 次隔日重试，之后永久放弃。
MAX_ATTEMPTS = 2
#: 单轮最多处理条数（另受每晚上限剩余量约束）。
_BATCH_PER_ROUND = 20
#: 轮询间隔（env 可调，默认 5 分钟一轮）。
_POLL_SEC = env_int("EPISODE_STILL_POLL_SEC", 300, 10, 86400)
#: 条与条之间的停顿（不连珠炮打挂载；测试可置 0）。
_ITEM_PAUSE_SEC = 1.0
#: 近黑判定：灰度均值低于此值视为黑场（0-255）。
_DARK_LUMINANCE = 6.0
#: 帧字节下限：小于此值多半是坏帧/空帧。
_MIN_FRAME_BYTES = 1024
#: 出图宽度（剧照横版 640 足够列表/详情展示，缩略图由 image_store 再派生）。
_FRAME_WIDTH = 640

_STATS_LOCK = threading.Lock()
_STATS = {"landed": 0, "failed": 0, "skipped": 0,
          "yielded": 0, "busy": 0, "quota": 0}


def _bump(outcome: str) -> None:
    with _STATS_LOCK:
        if outcome in _STATS:
            _STATS[outcome] += 1


def resolve_config(db) -> dict:
    """读本家族配置（类型化＋钳制）；读不到回代码默认，绝不抛。"""
    defaults = {
        key: ("true" if value is True else "false" if value is False
              else str(value))
        for key, value in CONFIG_DEFAULTS.items()
    }
    try:
        raw = _store.read_values(db, list(CONFIG_DEFAULTS), defaults)
    except Exception:  # noqa: BLE001 — 配置层异常回落默认，不许打死工人
        logger.warning("截图补剧照配置读取失败，回落代码默认", exc_info=True)
        raw = defaults
    out: dict = {}
    for key, default in CONFIG_DEFAULTS.items():
        value = raw.get(key, "")
        if isinstance(default, bool):
            out[key] = str(value).strip().lower() in ("true", "1", "yes", "on")
            continue
        try:
            num = int(str(value).strip())
        except (TypeError, ValueError):
            num = default
        lo, hi = _LIMITS[key]
        out[key] = max(lo, min(hi, num))
    return out


# ---------------------------------------------------------------------------
# 并发闸（信号量，大小随配置；配置变更时换新闸）
# ---------------------------------------------------------------------------
_GATE_LOCK = threading.Lock()
_GATE: threading.Semaphore | None = None
_GATE_SIZE = 0


def _gate(size: int) -> threading.Semaphore:
    global _GATE, _GATE_SIZE
    with _GATE_LOCK:
        if _GATE is None or _GATE_SIZE != size:
            _GATE = threading.Semaphore(size)
            _GATE_SIZE = size
        return _GATE


# ---------------------------------------------------------------------------
# 候选与尝试台账
# ---------------------------------------------------------------------------
def _day_start(now: datetime | None = None) -> datetime:
    now = now or datetime.now()
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _empty(col):
    return or_(col.is_(None), col == "")


def _is_imageless(item) -> bool:
    """四图字段全空才算完全无图（任一有值即有图）。"""
    return not any(
        (getattr(item, field, None) or "").strip()
        for field in ("poster_path", "primary_image_url",
                      "backdrop_path", "backdrop_image_url")
    )


def _candidate_ok(item) -> bool:
    """单条复核：与 find_candidates 的 SQL 口径逐项一致。"""
    if item is None or item.item_type != "episode":
        return False
    if item.deleted_at is not None or item.merged_into_id is not None:
        return False
    if getattr(item, "metadata_locked", False):
        return False
    if not (item.file_path or "").strip():
        return False
    if (item.container or "").strip().lower() == "iso":
        return False
    return _is_imageless(item)


def _attempt_allowed(attempt, now: datetime | None = None) -> bool:
    """尝试门：没试过可试；失败未满 MAX_ATTEMPTS 且上次在今天之前可重试。"""
    if attempt is None:
        return True
    if attempt.status != "failed":
        return False
    if (attempt.attempts or 0) >= MAX_ATTEMPTS:
        return False
    if attempt.last_attempt_at is None:
        return True
    return attempt.last_attempt_at < _day_start(now)


def find_candidates(db, limit: int) -> list:
    """取本轮待补的单集（id 升序，长尾先补）；口径见模块 docstring。"""
    if limit <= 0:
        return []
    day_start = _day_start()
    att = em.EpisodeStillAttempt
    return (
        db.query(em.MediaItem)
        .outerjoin(att, att.item_id == em.MediaItem.id)
        .filter(
            em.MediaItem.item_type == "episode",
            em.MediaItem.deleted_at.is_(None),
            em.MediaItem.merged_into_id.is_(None),
            or_(em.MediaItem.metadata_locked.is_(False),
                em.MediaItem.metadata_locked.is_(None)),
            em.MediaItem.file_path.isnot(None),
            em.MediaItem.file_path != "",
            _empty(em.MediaItem.poster_path),
            _empty(em.MediaItem.primary_image_url),
            _empty(em.MediaItem.backdrop_path),
            _empty(em.MediaItem.backdrop_image_url),
            or_(em.MediaItem.container.is_(None),
                func.lower(em.MediaItem.container) != "iso"),
            or_(
                att.item_id.is_(None),
                and_(
                    att.status == "failed",
                    att.attempts < MAX_ATTEMPTS,
                    att.last_attempt_at < day_start,
                ),
            ),
        )
        .order_by(em.MediaItem.id.asc())
        .limit(limit)
        .all()
    )


def nightly_used(db, now: datetime | None = None) -> int:
    """今日已尝试条数：每条每天最多被尝试一次（尝试门保证），故
    last_attempt_at 落在今天的行数即今日消耗量。"""
    return (
        db.query(em.EpisodeStillAttempt)
        .filter(em.EpisodeStillAttempt.last_attempt_at >= _day_start(now))
        .count()
    )


def _record_attempt(db, item_id: int, ok: bool, error: str = "") -> None:
    att = (
        db.query(em.EpisodeStillAttempt)
        .filter(em.EpisodeStillAttempt.item_id == item_id)
        .first()
    )
    if att is None:
        att = em.EpisodeStillAttempt(item_id=item_id, attempts=0)
        db.add(att)
    att.attempts = (att.attempts or 0) + 1
    att.last_attempt_at = datetime.now()
    if ok:
        att.status = "done"
        att.last_error = None
    else:
        att.status = "given_up" if att.attempts >= MAX_ATTEMPTS else "failed"
        att.last_error = (error or "截帧失败")[:255]
    db.commit()


# ---------------------------------------------------------------------------
# 截帧（ffmpeg 有界读）
# ---------------------------------------------------------------------------
def seek_seconds(item) -> float:
    """截帧位置：时长约 1/3；时长未知/太短时用固定 10 秒兜底。"""
    ticks = (getattr(item, "duration_ticks", 0)
             or getattr(item, "metadata_runtime_ticks", 0) or 0)
    duration = ticks / 10_000_000.0
    if duration >= 30:
        return duration / 3.0
    return 10.0


def _frame_luminance(data: bytes) -> float | None:
    """帧的灰度均值（近黑判定）；解不了返回 None（按不黑处理）。"""
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            gray = img.convert("L").resize((16, 9))
            px = list(gray.getdata())
        return sum(px) / len(px) if px else None
    except Exception:  # noqa: BLE001 — 判定失败不许拖累截帧主流程
        return None


def _grab_frame(path: str, headers: dict, seek: float, cfg: dict) -> bytes | None:
    """在 seek 处截一帧 JPEG 字节；失败/超时/坏帧一律 None（不重试）。

    有界读：``-probesize`` 钳住探测读量、``-analyzeduration`` 钳住
    分析时长、子进程超时兜底；``-ss`` 在 ``-i`` 前做输入侧 seek，
    HTTP 输入走 Range 直达目标帧附近，不整文件下载。
    """
    if not shutil.which(FFMPEG):
        logger.warning("截图补剧照：服务器未安装 ffmpeg，跳过")
        return None
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-y"]
    if headers:
        cmd += ["-headers",
                "".join(f"{k}: {v}\r\n" for k, v in headers.items())]
    cmd += [
        "-probesize", str(cfg[KEY_PROBE_MB] * 1024 * 1024),
        "-analyzeduration", "10000000",
        "-ss", f"{seek:.3f}",
        "-i", path,
        "-frames:v", "1",
        "-vf", f"scale={_FRAME_WIDTH}:-2",
        "-f", "image2pipe", "-vcodec", "mjpeg", "pipe:1",
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, timeout=cfg[KEY_TIMEOUT_SEC])
    except subprocess.TimeoutExpired:
        logger.warning("截图补剧照截帧超时（%ss）: %s",
                       cfg[KEY_TIMEOUT_SEC], path[:120])
        return None
    except OSError as exc:
        logger.warning("截图补剧照截帧启动失败: %s", exc)
        return None
    if proc.returncode != 0 or not proc.stdout \
            or len(proc.stdout) < _MIN_FRAME_BYTES:
        tail = (proc.stderr or b"").decode("utf-8", "replace").strip()[-200:]
        logger.warning("截图补剧照截帧失败 rc=%s: %s",
                       proc.returncode, tail)
        return None
    return proc.stdout


def capture_still(resolved, item, cfg: dict) -> bytes | None:
    """截一帧（测试可替身本函数或 _grab_frame）：近黑时换 1/2 处再截
    一次，最终只返回一帧；两处都近黑返回 None 按失败记账。"""
    path, headers, _size, _container = resolved
    data = _grab_frame(path, headers, seek_seconds(item), cfg)
    if data is None:
        return None
    lum = _frame_luminance(data)
    if lum is not None and lum < _DARK_LUMINANCE:
        ticks = (getattr(item, "duration_ticks", 0)
                 or getattr(item, "metadata_runtime_ticks", 0) or 0)
        duration = ticks / 10_000_000.0
        if duration >= 30:
            alt = _grab_frame(path, headers, duration / 2.0, cfg)
            if alt is not None:
                alt_lum = _frame_luminance(alt)
                if alt_lum is None or alt_lum >= lum:
                    data, lum = alt, alt_lum
        if lum is not None and lum < _DARK_LUMINANCE:
            return None  # 两处都近黑：不落黑图，按失败隔日再议
    return data


def _land(item, data: bytes) -> str:
    """把帧字节落进本地图床（与 image_store 相同的分片布局），
    返回落盘绝对路径。tmp 唯一名＋os.replace 原子发布。"""
    digest = hashlib.sha1(
        f"episode-still:{item.guid}".encode("utf-8", "ignore")
    ).hexdigest()[:24]
    path = os.path.join(image_store.image_dir(), digest[:2], digest + ".jpg")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + f".{os.getpid()}.{uuid.uuid4().hex}.part"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)
    return path


# ---------------------------------------------------------------------------
# 单条处理与轮次
# ---------------------------------------------------------------------------
def process_item(db, item_id: int, cfg: dict | None = None) -> str:
    """同步处理一条（worker 本体，测试可直调）。返回结果分类：

    - ``"landed"``：截帧落盘并回写 poster_path＋来源标记；
    - ``"failed"``：真尝试了但没截到（已记尝试台账）；
    - ``"skipped"``：不合候选口径/尝试门（有图、非单集、锁定、
      已补成、已放弃、今天已试过）；
    - ``"quota"``：今晚上限已满，未尝试；
    - ``"yielded"``：前台活跃让路，未尝试；
    - ``"busy"``：并发闸被占，未尝试。
    只写图片字段与尝试台账，绝不碰 enrich_status 等刮削状态。
    """
    if cfg is None:
        cfg = resolve_config(db)
    item = (
        db.query(em.MediaItem).filter(em.MediaItem.id == item_id).first()
    )
    if not _candidate_ok(item):
        return "skipped"
    att = (
        db.query(em.EpisodeStillAttempt)
        .filter(em.EpisodeStillAttempt.item_id == item_id)
        .first()
    )
    if not _attempt_allowed(att):
        return "skipped"
    if nightly_used(db) >= cfg[KEY_NIGHTLY_LIMIT]:
        return "quota"
    if foreground_activity.active():
        return "yielded"
    gate = _gate(cfg[KEY_CONCURRENCY])
    if not gate.acquire(blocking=False):
        return "busy"
    try:
        resolved, _kind = media_probe.resolve_probe_input(db, item)
        if not resolved:
            _record_attempt(db, item_id, ok=False,
                            error="无法解析读取地址")
            return "failed"
        data = capture_still(resolved, item, cfg)
        if data is None:
            _record_attempt(db, item_id, ok=False, error="截帧失败")
            return "failed"
        landed = _land(item, data)
        item.poster_path = landed
        item.primary_image_source = "screenshot"
        try:
            item.poster_blur_hash = blurhash_util.encode_from_file(landed)
        except Exception:  # noqa: BLE001 — 占位算不出不拖累落图
            item.poster_blur_hash = None
        db.commit()
        _record_attempt(db, item_id, ok=True)
        return "landed"
    finally:
        gate.release()


def run_round(db=None) -> dict:
    """跑一轮补图（守护线程与测试共用）：返回本轮各结果计数。"""
    own = db is None
    db = db or SessionLocal()
    try:
        counts = {"landed": 0, "failed": 0, "skipped": 0,
                  "yielded": 0, "busy": 0, "quota": 0}
        cfg = resolve_config(db)
        if not cfg[KEY_ENABLED] or not image_store.enabled():
            return counts
        remaining = cfg[KEY_NIGHTLY_LIMIT] - nightly_used(db)
        if remaining <= 0:
            return counts
        for item in find_candidates(db, min(_BATCH_PER_ROUND, remaining)):
            outcome = process_item(db, item.id, cfg)
            counts[outcome] = counts.get(outcome, 0) + 1
            _bump(outcome)
            if outcome == "yielded":
                break  # 前台活跃：整轮停手，下一轮再来
            time.sleep(_ITEM_PAUSE_SEC)  # 条与条之间留口气
        return counts
    finally:
        if own:
            db.close()


def stats(db=None) -> dict:
    """当前状态（健康检查 / 测试用）。"""
    own = db is None
    db = db or SessionLocal()
    try:
        att = em.EpisodeStillAttempt
        with _STATS_LOCK:
            base = dict(_STATS)
        return {
            **base,
            "used_tonight": nightly_used(db),
            "attempts_total": db.query(att).count(),
            "done": db.query(att).filter(att.status == "done").count(),
            "given_up": db.query(att).filter(
                att.status == "given_up").count(),
        }
    finally:
        if own:
            db.close()


# ---------------------------------------------------------------------------
# 守护线程（注册进 background_tasks，仅 worker 上下文）
# ---------------------------------------------------------------------------
_thread: threading.Thread | None = None
_start_lock = threading.Lock()
_stop_event = threading.Event()


def _loop() -> None:
    while not _stop_event.is_set():
        try:
            run_round()
        except Exception:  # noqa: BLE001 — 单轮失败不许杀守护线程
            logger.warning("截图补剧照轮次失败", exc_info=True)
        _stop_event.wait(_POLL_SEC)


def start() -> bool:
    """启动截图补剧照守护线程。返回 True 表示已启动（总开关关时
    线程空转，与 cover_mirror 同口径）。"""
    global _thread
    with _start_lock:
        if _thread and _thread.is_alive():
            return True
        _stop_event.clear()
        _thread = threading.Thread(
            target=_loop, name="episode-still", daemon=True)
        _thread.start()
        try:
            from backend.emby_server import worker_registry as _wr

            _wr.register("episode_still", _thread)
        except Exception:  # noqa: BLE001 — 注册失败不影响工人本体
            logger.debug("截图补剧照工人注册失败（可忽略）", exc_info=True)
        return True
