"""片头片尾片段（Media Segments）——设计稿 design-2-intro-skip.md 一期实现。

片段表 ``emby_media_segments`` 是唯一事实来源：一切来源（手动标记、章节
派生、后续期的固定规则 / 在线片头库 / 音频指纹）都先落这张表，下发只读
本地表，绝不在播放热路径上现查外部数据（旧 IntroDB 管道就死在这里）。

下发双通道（同一张表出数据）：
- 主通道：Emby 原生 Chapters + MarkerType（见 ``build_chapters_dto``，
  由 ``api._chapters_for_item`` 调用，详情 DTO 与 PlaybackInfo 共用）；
- 辅通道：Jellyfin 形 ``GET /MediaSegments/{itemId}``（见
  ``media_segments_payload``）。

优先级（§3.5）：manual > fixed > chapter > theintrodb / introdb >
fingerprint。自动来源永不覆盖高优先级行；被管理员 suppressed 的自动
片段不下发，也不会被后续自动同步复活。
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime

from backend.emby_server import models as em
from backend.integrations import store

logger = logging.getLogger(__name__)

#: 片头片尾总开关（仅 SystemConfig 键，非 env）。关时主通道只下发真实
#: 章节、辅通道返回空——行为回退到「只有章节菜单」，灰度可回滚。
KEY_MEDIA_SEGMENTS_ENABLED = "media_segments_enabled"

SEGMENT_TYPES = ("intro", "recap", "outro", "preview", "commercial")
SOURCES = ("manual", "fixed", "chapter", "theintrodb", "introdb", "fingerprint")
_SOURCE_RANK = {name: i for i, name in enumerate(SOURCES)}

#: MediaSegments Type 出站映射（Jellyfin 枚举首字母大写）。
_TYPE_OUT = {
    "intro": "Intro",
    "recap": "Recap",
    "outro": "Outro",
    "preview": "Preview",
    "commercial": "Commercial",
}
_TYPE_IN = {v.lower(): k for k, v in _TYPE_OUT.items()}

# 章节名派生模式（§5.3，仿 Jellyfin 官方 Chapter Segments Provider）：
# 只读文件内已有章节标题做不区分大小写的模式匹配，零解码、零额外拉流。
_INTRO_RE = re.compile(r"intro|opening|片头|开场|theme|\bop\b", re.IGNORECASE)
_RECAP_RE = re.compile(r"recap|previously|前情提要|上集回顾", re.IGNORECASE)
_OUTRO_RE = re.compile(r"credits|ending|片尾|staff|cast|\bed\b", re.IGNORECASE)
#: 无名章节（"Chapter 1" / 纯数字 / 空）不派生。
_UNNAMED_RE = re.compile(r"^\s*(chapter\s*)?\d+\s*$", re.IGNORECASE)


def media_segments_enabled(db) -> bool:
    """片头片尾总开关（默认开）。读失败 fail-safe 回默认开并记日志——
    读法与 playback_strategy 的同类开关同款（store 热读）。"""
    try:
        raw = (store.get_value(db, KEY_MEDIA_SEGMENTS_ENABLED, "true") or "").strip().lower()
    except Exception:  # noqa: BLE001 - 测试桩/异常 DB 场景下保默认
        logger.warning("media_segments_enabled 读取失败，回默认开", exc_info=True)
        return True
    return raw not in ("0", "false", "no", "off")


# ==================== 章节解析与派生 ====================

def parse_ffprobe_chapters(data) -> list:
    """ffprobe ``-show_chapters`` 输出 → ``[{name, start_ticks}]``。

    只存名字与起点（§3.2）：终点由下一章起点 / 条目时长推导，不存图片
    等大字段。输入缺失 / 形状不对一律回空列表（缺失不判错）。
    """
    out = []
    for ch in (data or {}).get("chapters") or []:
        if not isinstance(ch, dict):
            continue
        try:
            start = int(round(float(ch.get("start_time") or 0) * 10_000_000))
        except (TypeError, ValueError):
            continue
        tags = ch.get("tags") or {}
        name = str(tags.get("title") or tags.get("name") or "").strip()
        out.append({"name": name, "start_ticks": max(0, start)})
    out.sort(key=lambda c: c["start_ticks"])
    return out


def dump_chapters(chapters) -> str:
    return json.dumps(list(chapters or []), ensure_ascii=False)


def load_chapters(item) -> list:
    """条目 ``chapters_json`` → 章节列表；未探到 / 坏 JSON 一律回空。"""
    raw = getattr(item, "chapters_json", None)
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _classify_chapter_name(name: str):
    if _INTRO_RE.search(name):
        return "intro"
    if _RECAP_RE.search(name):
        return "recap"
    if _OUTRO_RE.search(name):
        return "outro"
    return None


def derive_segments_from_chapters(chapters, duration_ticks) -> list:
    """章节名派生片段（§5.3）：命中章节的 [本章起点, 下一章起点) 即片段，
    片尾类终点取条目时长。每种类型只取最早命中的一章。"""
    ordered = sorted(chapters or [],
                     key=lambda c: int(c.get("start_ticks") or 0))
    duration = int(duration_ticks or 0)
    derived = []
    seen = set()
    for i, ch in enumerate(ordered):
        name = str(ch.get("name") or "").strip()
        if not name or _UNNAMED_RE.match(name):
            continue
        seg_type = _classify_chapter_name(name)
        if not seg_type or seg_type in seen:
            continue
        start = int(ch.get("start_ticks") or 0)
        if seg_type == "outro":
            end = duration
        elif i + 1 < len(ordered):
            end = int(ordered[i + 1].get("start_ticks") or 0)
        else:
            end = duration
        if end <= start:
            continue
        seen.add(seg_type)
        derived.append({
            "segment_type": seg_type,
            "start_ticks": start,
            "end_ticks": end,
            "source_detail": f"章节名：{name}"[:255],
        })
    return derived


# ==================== 写入侧（来源同步 / 手动标记） ====================

def sync_chapter_segments(db, item, chapters) -> None:
    """按最新章节重建本条目的 chapter 来源片段（探测写回时调用）。

    - 只动 source='chapter' 的行：manual / fixed 等其它来源不碰；
    - 被 suppressed 的 chapter 行保留原位且不被新派生覆盖（§3.1：
      被禁用的自动片段不被后续自动任务复活）；
    - 不 commit，事务归调用方（探测 write_back 统一提交）。
    """
    derived = derive_segments_from_chapters(
        chapters, int(getattr(item, "duration_ticks", 0) or 0))
    existing = (db.query(em.MediaSegment)
                .filter_by(item_id=item.id, source="chapter").all())
    suppressed_types = {r.segment_type for r in existing if r.is_suppressed}
    for row in existing:
        if not row.is_suppressed:
            db.delete(row)
    db.flush()
    for d in derived:
        if d["segment_type"] in suppressed_types:
            continue
        db.add(em.MediaSegment(item_id=item.id, source="chapter", **d))
    db.flush()


def apply_probe_chapters(db, item, chapters) -> None:
    """探测拿到章节后的统一落点：写 ``chapters_json`` + 同步派生片段。

    章节为空时不动旧数据：头尾窗口对个别 MP4 可能漏检章节（moov 位置），
    「探到多少算多少、缺失不判错」——不能让一次漏检清掉已有章节。
    不 commit，事务归调用方。
    """
    if not chapters:
        return
    item.chapters_json = dump_chapters(chapters)
    sync_chapter_segments(db, item, chapters)


def _validate_segment(segment_type, start_ticks, end_ticks) -> None:
    from fastapi import HTTPException

    if segment_type not in SEGMENT_TYPES:
        raise HTTPException(status_code=400, detail="segment_type 不合法")
    try:
        start = int(start_ticks)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="start_ticks 不合法")
    if start < 0:
        raise HTTPException(status_code=400, detail="start_ticks 不能为负")
    if end_ticks is not None:
        try:
            end = int(end_ticks)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="end_ticks 不合法")
        if end <= start:
            raise HTTPException(status_code=400, detail="end_ticks 必须大于 start_ticks")


def create_manual_segment(db, item, segment_type, start_ticks, end_ticks):
    """新建 / 更新一条手动片段（同条目同类型唯一一行，重复提交即更新）。"""
    _validate_segment(segment_type, start_ticks, end_ticks)
    row = (db.query(em.MediaSegment)
           .filter_by(item_id=item.id, segment_type=segment_type,
                      source="manual")
           .first())
    if row is None:
        row = em.MediaSegment(item_id=item.id, segment_type=segment_type,
                              source="manual")
        db.add(row)
    row.start_ticks = int(start_ticks)
    row.end_ticks = None if end_ticks is None else int(end_ticks)
    row.source_detail = "管理员手动标记"
    row.is_suppressed = False
    row.updated_at = datetime.now()
    db.flush()
    return row


def set_suppressed(db, row, suppressed: bool):
    """禁用 / 恢复一条自动片段（手动片段不适用 suppress 语义）。"""
    row.is_suppressed = bool(suppressed)
    row.updated_at = datetime.now()
    db.flush()
    return row


def delete_segment(db, row) -> None:
    db.delete(row)
    db.flush()


# ==================== 读出侧（优先级解析与双通道组装） ====================

def all_segments(db, item) -> list:
    """条目的全部片段行（含被禁用的），按类型序 + 来源优先级排序。"""
    rows = db.query(em.MediaSegment).filter_by(item_id=item.id).all()
    return sorted(rows, key=lambda r: (
        SEGMENT_TYPES.index(r.segment_type) if r.segment_type in SEGMENT_TYPES else 99,
        _SOURCE_RANK.get(r.source, 99)))


def winning_segments(db, item) -> list:
    """§3.5 优先级解析：每种类型取优先级最高且未被 suppressed 的一行。"""
    best = {}
    for row in db.query(em.MediaSegment).filter_by(item_id=item.id).all():
        if row.is_suppressed:
            continue
        cur = best.get(row.segment_type)
        if cur is None or _SOURCE_RANK.get(row.source, 99) < _SOURCE_RANK.get(cur.source, 99):
            best[row.segment_type] = row
    return [best[t] for t in SEGMENT_TYPES if t in best]


def _safe_winning(db, item) -> list:
    """winning_segments 的 fail-safe 版：片段表读失败时回退「无片段」。

    下发组装挂在详情 / PlaybackInfo 热路径上，片段侧任何异常都不许
    拖垮主组装（旧 _chapters_for_item 恒回 [] 时代的契约，回归测试
    test_chapters_helper_fail_safe 钉死）。
    """
    try:
        return winning_segments(db, item)
    except Exception:  # noqa: BLE001
        logger.warning("片段胜出解析失败 item=%s，回退无片段",
                       getattr(item, "id", "?"), exc_info=True)
        return []


def build_chapters_dto(db, item) -> list:
    """主通道组装（§4.1）：真实章节 + 胜出片段的标记章节。

    - 真实章节 MarkerType='Chapter'（顺带补齐客户端章节菜单）；
    - intro → IntroStart + IntroEnd；outro → CreditsStart（Emby 枚举
      没有 CreditsEnd，片尾语义是「从 CreditsStart 到文件结束」）；
    - recap / preview / commercial 在 Emby 枚举里没有对应值，只走辅
      通道，不进主通道，避免客户端误读；
    - 开关关时只下发真实章节。
    """
    out = []
    for i, ch in enumerate(load_chapters(item)):
        name = str(ch.get("name") or "").strip() or f"Chapter {i + 1}"
        out.append({
            "Name": name,
            "StartPositionTicks": int(ch.get("start_ticks") or 0),
            "MarkerType": "Chapter",
        })
    if media_segments_enabled(db):
        for seg in _safe_winning(db, item):
            if seg.segment_type == "intro":
                out.append({"Name": "Intro",
                            "StartPositionTicks": int(seg.start_ticks),
                            "MarkerType": "IntroStart"})
                if seg.end_ticks:
                    out.append({"Name": "Intro",
                                "StartPositionTicks": int(seg.end_ticks),
                                "MarkerType": "IntroEnd"})
            elif seg.segment_type == "outro":
                out.append({"Name": "Credits",
                            "StartPositionTicks": int(seg.start_ticks),
                            "MarkerType": "CreditsStart"})
    out.sort(key=lambda c: c["StartPositionTicks"])
    return out


def normalize_include_types(raw) -> set:
    """``includeSegmentTypes`` 参数（Jellyfin 口径，逗号分隔、大小写不敏感）
    → 内部类型集合；空 = 全部。"""
    if not raw:
        return set()
    out = set()
    for part in str(raw).split(","):
        key = part.strip().lower()
        if key in _TYPE_IN:
            out.add(_TYPE_IN[key])
        elif key in SEGMENT_TYPES:
            out.add(key)
    return out


def media_segments_payload(db, item, include_types=None) -> dict:
    """辅通道组装（§4.2）：Jellyfin 形分页信封，只读本地片段表。

    outro 的 end_ticks 为空时用条目时长补齐；时长也未知则该条不下发
    （没有终点的片段对客户端无意义）。开关关时返回空信封。
    """
    items = []
    if media_segments_enabled(db):
        duration = int(getattr(item, "duration_ticks", 0) or 0)
        wanted = set(include_types or set())
        for seg in _safe_winning(db, item):
            if wanted and seg.segment_type not in wanted:
                continue
            end = seg.end_ticks
            if seg.segment_type == "outro" and not end:
                end = duration
            if not end:
                continue
            items.append({
                "Id": str(seg.id),
                "ItemId": item.guid,
                "Type": _TYPE_OUT[seg.segment_type],
                "StartTicks": int(seg.start_ticks),
                "EndTicks": int(end),
            })
    return {"Items": items, "TotalRecordCount": len(items), "StartIndex": 0}


def segment_row_dto(row, item_guid: str = "") -> dict:
    """管理侧 / IntroMarkers 读口径的片段行形状（全来源、含 suppressed）。"""
    return {
        "Id": row.id,
        "ItemId": item_guid,
        "SegmentType": row.segment_type,
        "Type": _TYPE_OUT.get(row.segment_type, row.segment_type),
        "StartTicks": int(row.start_ticks or 0),
        "EndTicks": None if row.end_ticks is None else int(row.end_ticks),
        "Source": row.source,
        "SourceDetail": row.source_detail or "",
        "IsSuppressed": bool(row.is_suppressed),
    }
