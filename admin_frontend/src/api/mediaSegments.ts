/** 片头片尾标记 API（/api/admin/media-segments/*，见 backend/api/admin_segments.py） */
import { del, get, post } from '@/utils/request'

export interface MediaSegmentRow {
  Id: number
  ItemId: string
  SegmentType: string
  Type: string
  StartTicks: number
  EndTicks: number | null
  Source: string
  SourceDetail: string
  IsSuppressed: boolean
}

export interface MediaSegmentListResponse {
  item: {
    id: number
    guid: string
    name: string
    item_type: string
    duration_ticks: number | null
  }
  items: MediaSegmentRow[]
  winning: MediaSegmentRow[]
}

export const fetchItemSegments = (guidOrId: string) =>
  get<MediaSegmentListResponse>(`/media-segments/items/${encodeURIComponent(guidOrId)}/segments`)

export const createItemSegment = (
  guidOrId: string,
  body: { segment_type: string; start_ticks: number; end_ticks: number | null },
) => post<MediaSegmentRow>(`/media-segments/items/${encodeURIComponent(guidOrId)}/segments`, body)

export const deleteSegment = (segmentId: number) =>
  del<{ ok: boolean }>(`/media-segments/segments/${segmentId}`)

export const setSegmentSuppressed = (segmentId: number, isSuppressed: boolean) =>
  post<MediaSegmentRow>(`/media-segments/segments/${segmentId}/suppress`, {
    is_suppressed: isSuppressed,
  })
