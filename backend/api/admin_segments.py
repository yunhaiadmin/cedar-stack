"""管理端：片头片尾手动标记 API（设计稿 design-2-intro-skip.md §4.3）。

管理后台不走 Emby token 口径，统一 Bearer 管理 JWT（require_staff）。
与 Emby 侧 IntroMarkers 端点共用 media_segments 模块的同一套
CRUD / 优先级 / suppress 语义，避免两套口径。写操作记审计。
"""

from __future__ import annotations
from backend import go_biz

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.api.admin_core import _audit
from backend.database import get_db
from backend.emby_server import media_segments as segments
from backend.emby_server import models as em
from backend.emby_server.portal import require_staff

router = APIRouter(prefix="/api/admin/media-segments",
                   tags=["admin-media-segments"],
                   dependencies=[Depends(require_staff)])


class SegmentBody(BaseModel):
    segment_type: str
    start_ticks: int
    end_ticks: int | None = None


class SuppressBody(BaseModel):
    is_suppressed: bool = True


def _find_item(db: Session, guid_or_id: str) -> em.MediaItem:
    item = (db.query(em.MediaItem)
            .filter((em.MediaItem.guid == guid_or_id)
                    | (em.MediaItem.id == guid_or_id))
            .first())
    if item is None:
        raise HTTPException(status_code=404, detail="条目不存在")
    return item


def _find_segment(db: Session, segment_id: int) -> em.MediaSegment:
    row = db.query(em.MediaSegment).filter_by(id=segment_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="片段不存在")
    return row


@router.get("/items/{guid_or_id}/segments")
def list_segments(guid_or_id: str, db: Session = Depends(get_db), staff=Depends(require_staff), request: Request = None):
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, staff, db, face="admin")
    if _fwd is not None:
        return _fwd
    item = _find_item(db, guid_or_id)
    rows = segments.all_segments(db, item)
    return {
        "item": {"id": item.id, "guid": item.guid, "name": item.name,
                 "item_type": item.item_type,
                 "duration_ticks": item.duration_ticks},
        "items": [segments.segment_row_dto(r, item.guid) for r in rows],
        "winning": [segments.segment_row_dto(r, item.guid)
                    for r in segments.winning_segments(db, item)],
    }


@router.post("/items/{guid_or_id}/segments")
def create_segment(guid_or_id: str, body: SegmentBody,
                   admin=Depends(require_staff),
                   db: Session = Depends(get_db), request: Request = None):
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    item = _find_item(db, guid_or_id)
    row = segments.create_manual_segment(
        db, item, body.segment_type, body.start_ticks, body.end_ticks)
    _audit(db, getattr(admin, "id", None), "media_segment.manual_upsert",
           "media_segment", row.id,
           {"item_guid": item.guid, "segment_type": row.segment_type,
            "start_ticks": row.start_ticks, "end_ticks": row.end_ticks})
    db.commit()
    db.refresh(row)
    return segments.segment_row_dto(row, item.guid)


@router.delete("/segments/{segment_id}")
def delete_segment(segment_id: int, admin=Depends(require_staff),
                   db: Session = Depends(get_db), request: Request = None):
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    row = _find_segment(db, segment_id)
    if row.source != "manual":
        raise HTTPException(
            status_code=400,
            detail="自动片段请用禁用（suppress），不直接删除")
    _audit(db, getattr(admin, "id", None), "media_segment.manual_delete",
           "media_segment", row.id,
           {"item_id": row.item_id, "segment_type": row.segment_type})
    segments.delete_segment(db, row)
    db.commit()
    return {"ok": True}


@router.post("/segments/{segment_id}/suppress")
def suppress_segment(segment_id: int, body: SuppressBody,
                     admin=Depends(require_staff),
                     db: Session = Depends(get_db), request: Request = None):
    # Go biz 灰度·管理分面（G8）：鉴权依赖已跑完，命中灰度 →
    # Go 组装；未命中/回落 → 本地组装（与开关关时逐字一致）。
    _fwd = go_biz.maybe_forward_biz(request, admin, db, face="admin")
    if _fwd is not None:
        return _fwd
    row = _find_segment(db, segment_id)
    segments.set_suppressed(db, row, body.is_suppressed)
    _audit(db, getattr(admin, "id", None), "media_segment.suppress",
           "media_segment", row.id, {"suppressed": body.is_suppressed})
    db.commit()
    db.refresh(row)
    return segments.segment_row_dto(row)
