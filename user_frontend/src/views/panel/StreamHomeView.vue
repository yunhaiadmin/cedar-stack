<script setup lang="ts">
/**
 * 片库首页（/library，批 3 —— 参考站 /stream 首页对应面）
 * 骨架：全幅 Hero 轮播 + 继续观看 16:9 卡行 + 海报横滑行（数据驱动）。
 * 数据口径全部复用现行接口，不新造：
 * - Hero / 海报行：Emby 协议口 getLatest + getViews 逐库 getItems；
 * - 继续观看：门户口径 getResume（与发现页同一只读口）；
 * - 下一集：协议口 getNextUp（2026-11-15 补齐友站同名分区）；
 * - 分区行：getHomeSections 的 recently_updated 分区（有才渲染）。
 * 播放入口：Hero「立即播放」打开 PlayerSchemeSheet（批 3 底部弹层形态：
 * 选版本 + 选线路，开始播放默认进网页播放器 /watch、第三方播放器保留），
 * 海报卡只进详情页、不挂播放入口。
 */
import { computed, onActivated, onMounted, ref } from 'vue'
import { RouterLink, useRouter } from 'vue-router'
import { Clapperboard, Play, Trash2 } from 'lucide-vue-next'
import { useToast } from '@/composables/useToast'
import { useUserStore } from '@/stores/user'
import StreamShell from '@/components/stream/StreamShell.vue'
import StreamHero, { type StreamHeroItem } from '@/components/stream/StreamHero.vue'
import StreamRow from '@/components/stream/StreamRow.vue'
import StreamPosterCard from '@/components/stream/StreamPosterCard.vue'
import { posterBlurHashOf } from '@/utils/blurhash'
import PlayerSchemeSheet from '@/components/panel/PlayerSchemeSheet.vue'
import { embyApi, type HomeSection, type PortalResumeItem } from '@/api'
import {
  embyApi as embyProtocol,
  backdropUrl,
  posterUrl,
  ticksToSeconds,
  type EmbyItem,
} from '@/api/emby'
import { imageAuthUrl } from '@/api/emby'

interface PosterRowData {
  key: string
  title: string
  count: number | null
  moreTo?: string
  items: Array<{ id: string; title: string; meta: string; rating: number | null; image: string; blurHash?: string | null }>
}

/* KeepAlive include 按组件 name 匹配：显式声明，保活命中不靠文件名推断 */
defineOptions({ name: 'StreamHomeView' })

const toast = useToast()
const userStore = useUserStore()
const router = useRouter()

/* ---------- 渐进渲染状态：五条腿各自 pending → ready / error，先到先画 ----------
   旧版 load() 两段瀑布全 settle 才撤占位：任一条腿慢（全局超时 30s）整页
   占位最长挂约 60s，数据到手也不先画（2026-11-14 用户真机截图实锤）。
   现每条腿独立落画：hero / 继续观看 / 分区 / 逐库行数据到位各自直接出
   （加载占位已按用户口径全删，2026-11-18）；部分失败给行级重试，只有
   全部为空 / 全失败才出整页错误态。 */
type LegStatus = 'pending' | 'ready' | 'error'

interface RowEntry {
  key: string
  status: LegStatus
  /** ready 且有内容时的行数据；ready 但该库没条目为 null，不渲染 */
  row: PosterRowData | null
  /** view 行重试所需的视图对象（section 行不用） */
  view?: EmbyItem
  title?: string
}

const heroItems = ref<StreamHeroItem[]>([])
const heroStatus = ref<LegStatus>('pending')
const resumeItems = ref<PortalResumeItem[]>([])
const resumeStatus = ref<LegStatus>('pending')
/* 下一集（2026-11-15 录屏核查补齐）：友站首页在继续观看下方有独立
   「下一集」分区（f047/f056），我方此前整区缺失。数据走现行协议口
   getNextUp（Emby NextUp 口径：每部已开看剧的第一集未看单集），
   卡形态与继续观看同模（16:9 缩略图 + 剧名 + 集信息行 + 时长行）。 */
const nextUpItems = ref<EmbyItem[]>([])
const nextUpStatus = ref<LegStatus>('pending')
const sectionRows = ref<RowEntry[]>([])
const sectionsStatus = ref<LegStatus>('pending')
const viewRows = ref<RowEntry[]>([])
/** views 腿口径：列表请求 + 逐库 items 全 settle 才离开 pending；
    列表本身失败才置 error（单库失败是 entry 级 error，不算整腿失败） */
const viewsStatus = ref<LegStatus>('pending')

const allSettled = computed(
  () =>
    heroStatus.value !== 'pending' &&
    resumeStatus.value !== 'pending' &&
    nextUpStatus.value !== 'pending' &&
    sectionsStatus.value !== 'pending' &&
    viewsStatus.value !== 'pending',
)
const hasContent = computed(
  () =>
    heroItems.value.length > 0 ||
    resumeItems.value.length > 0 ||
    nextUpItems.value.length > 0 ||
    sectionRows.value.some((r) => r.row) ||
    viewRows.value.some((r) => r.row),
)
/** 任一腿失败（五腿全 settled、无内容时才参与整页判定） */
const anyLegError = computed(
  () =>
    heroStatus.value === 'error' ||
    resumeStatus.value === 'error' ||
    nextUpStatus.value === 'error' ||
    sectionsStatus.value === 'error' ||
    viewsStatus.value === 'error',
)
/** 有失败且无内容 → 整页错误态（带重试） */
const showFatalError = computed(() => allSettled.value && !hasContent.value && anyLegError.value)
/** 五腿全部成功但库里没内容 → 空库空态（FE-04：与失败分开，不诱导重试） */
const showEmptyLibrary = computed(
  () => allSettled.value && !hasContent.value && !anyLegError.value,
)

/** 首页读请求分级超时（毫秒）：全局 axios 默认 30s 不动，只在本页调用点覆盖 */
const HOME_TIMEOUT_MS = 10_000
/** 保活页签静默刷新阈值：切回首页超过这个时长才后台刷新（不闪骨架） */
const HOME_REFRESH_TTL_MS = 5 * 60 * 1000
/** 首页 SWR 缓存有效期：超过即丢弃走冷加载 */
const HOME_CACHE_TTL_MS = 10 * 60 * 1000
const HOME_CACHE_VERSION = 2

/** 只对超时 / 网络失败重试一次（HTTP 错误是服务端明确答复，不重试） */
function isTimeoutOrNetwork(err: unknown): boolean {
  const e = err as { code?: string; response?: unknown; message?: string } | null
  if (!e || e.response) return false
  return (
    e.code === 'ECONNABORTED' ||
    e.code === 'ERR_NETWORK' ||
    /timeout/i.test(e.message || '') ||
    e.message === 'Network Error'
  )
}
async function fetchHome<T>(fn: () => Promise<T>): Promise<T> {
  try {
    return await fn()
  } catch (e) {
    if (isTimeoutOrNetwork(e)) return fn()
    throw e
  }
}

/* ---------- 首页 SWR 缓存（sessionStorage，按 user id + 会话序列隔离） ----------
   只存五条腿的原始 DTO 响应，不存拼好的图片地址（地址里带图片凭据，
   凭据不许进缓存）。冷启动 / 重进首页先用缓存秒画，再后台静默刷新替换。 */
interface HomeRawData {
  latest?: EmbyItem[]
  resume?: { items: PortalResumeItem[] }
  nextUp?: EmbyItem[]
  sections?: { sections: HomeSection[] }
  views?: EmbyItem[]
  viewItems?: Record<string, { Items: EmbyItem[]; TotalRecordCount: number }>
}
interface HomeCachePayload {
  v: number
  ts: number
  userId: number | string
  seq: number
  data: HomeRawData
}
/** 与 App.vue viewCacheKey 同口径（user id + sessionSeq）：登出 / 换号 /
    重新登录后 seq 递增，旧键不再命中 */
function homeCacheKey(): string {
  return `aetrix:stream-home:v${HOME_CACHE_VERSION}:${userStore.user?.id ?? 'guest'}#${userStore.sessionSeq}`
}
function readHomeCache(): HomeCachePayload | null {
  try {
    const key = homeCacheKey()
    const rawText = sessionStorage.getItem(key)
    if (!rawText) return null
    const parsed = JSON.parse(rawText) as HomeCachePayload
    if (
      parsed?.v !== HOME_CACHE_VERSION ||
      parsed.userId !== (userStore.user?.id ?? 'guest') ||
      parsed.seq !== userStore.sessionSeq ||
      typeof parsed.ts !== 'number' ||
      Date.now() - parsed.ts > HOME_CACHE_TTL_MS ||
      !parsed.data
    ) {
      sessionStorage.removeItem(key)
      return null
    }
    return parsed
  } catch {
    return null
  }
}
function writeHomeCache(data: HomeRawData) {
  try {
    const payload: HomeCachePayload = {
      v: HOME_CACHE_VERSION,
      ts: Date.now(),
      userId: userStore.user?.id ?? 'guest',
      seq: userStore.sessionSeq,
      data,
    }
    sessionStorage.setItem(homeCacheKey(), JSON.stringify(payload))
  } catch {
    /* 配额满 / 隐私模式：缓存写不进不影响页面 */
  }
}
/** 单条腿重试成功后把新数据并回缓存，避免下次冷启动又画旧的 */
function patchHomeCache(patch: Partial<HomeRawData>) {
  const cur = readHomeCache()
  writeHomeCache({ ...(cur?.data || {}), ...patch })
}

const pickerOpen = ref(false)
const pickerTitle = ref('')
const pickerItemId = ref<string | number | null>(null)

function metaOf(item: EmbyItem): string {
  const parts: string[] = []
  if (item.ProductionYear) parts.push(String(item.ProductionYear))
  if (item.Genres?.length) parts.push(item.Genres.slice(0, 2).join(' / '))
  return parts.join(' · ')
}

function toPoster(item: EmbyItem) {
  return {
    id: item.Id,
    title: item.Name,
    meta: metaOf(item),
    rating: item.CommunityRating ?? null,
    image: posterUrl(item, 520),
    blurHash: posterBlurHashOf(item),
  }
}

function resumeTitle(m: PortalResumeItem): string {
  return m.series_name || m.name
}
function resumeSub(m: PortalResumeItem): string {
  const parts: string[] = []
  if (m.type === 'series' && m.season_number != null && m.episode_number != null) {
    parts.push(`S${m.season_number} E${m.episode_number}`)
  }
  if (m.episode_name) parts.push(m.episode_name)
  return parts.join(' · ') || m.name
}
/** 进度行（录屏形态）：已看 X% · 播放位置。
    位置按 f047 实证用 m:ss 时码（0:22 / 0:07），不用 formatDuration 的
    「X分钟」粗粒度——22 秒会被它渲染成「0分钟」，与友站形态不符
    （2026-11-15 逐帧核查发现）；只改本行格式，不动共享 formatDuration。 */
function resumeProgress(m: PortalResumeItem): string {
  const parts: string[] = []
  /* 封顶 99 与详情页续看文案同口径（FE-20）：未看完不显示 100% */
  if (typeof m.progress === 'number') parts.push(`已看 ${Math.min(99, Math.round(m.progress))}%`)
  if (m.position_ticks) {
    const s = Math.max(0, Math.floor(ticksToSeconds(m.position_ticks)))
    const hh = Math.floor(s / 3600)
    const mm = Math.floor((s % 3600) / 60)
    const ss = s % 60
    const pad = (n: number) => String(n).padStart(2, '0')
    parts.push(hh > 0 ? `${hh}:${pad(mm)}:${pad(ss)}` : `${mm}:${pad(ss)}`)
  }
  return parts.join(' · ')
}
const hidingId = ref('')
/** 继续观看卡右上垃圾桶：隐藏这条（现行 hideResumeItem 口径，可在别处恢复） */
async function hideResume(m: PortalResumeItem) {
  if (hidingId.value) return
  hidingId.value = m.id
  try {
    await embyApi.hideResumeItem(m.id)
    resumeItems.value = resumeItems.value.filter((x) => x.id !== m.id)
    /* 缓存里的续看列表同步摘掉，否则下次冷启动秒画会先把这条画回来 */
    const cached = readHomeCache()
    if (cached?.data.resume) {
      patchHomeCache({
        resume: { items: (cached.data.resume.items || []).filter((x) => x.id !== m.id) },
      })
    }
    toast.success('已从继续观看里移除')
  } catch {
    toast.error('移除失败，请稍后再试')
  } finally {
    hidingId.value = ''
  }
}
const hidingNextUpId = ref('')
/** 下一集卡右上垃圾桶：按剧关闭下一集推送（hideNextUpItem 口径，
 * 后端按「被关那集仍是当前下一集」才排除；看了新集自动失效，可恢复） */
async function hideNextUp(m: EmbyItem) {
  if (hidingNextUpId.value) return
  hidingNextUpId.value = m.Id
  try {
    await embyApi.hideNextUpItem(m.Id)
    nextUpItems.value = nextUpItems.value.filter((x) => x.Id !== m.Id)
    /* 缓存里的下一集列表同步摘掉，否则下次冷启动秒画会先把这张卡画回来 */
    const cached = readHomeCache()
    if (cached?.data.nextUp) {
      patchHomeCache({
        nextUp: (cached.data.nextUp || []).filter((x) => x.Id !== m.Id),
      })
    }
    toast.success('已隐藏这部剧的下一集')
  } catch {
    toast.error('隐藏失败，请稍后再试')
  } finally {
    hidingNextUpId.value = ''
  }
}
/** FE-21：续看/下一集卡的直达播放钮——不绕详情页两跳，直进网页播放器；
 * 剧集续看播最近在看的那一集（episode_id），电影播本身；下一集播该集本身。
 * at 不传：播放器按现行契约自己读 UserData 断点续播。 */
function playResume(m: PortalResumeItem) {
  void router.push({ name: 'web-player', params: { id: m.episode_id || m.id } })
}
function playNextUp(m: EmbyItem) {
  void router.push({ name: 'web-player', params: { id: m.Id } })
}
function resumeImage(m: PortalResumeItem): string {
  return m.poster_url ? imageAuthUrl(m.poster_url, 640) : ''
}
/** 缩略图加载失败（个别条目图 404 等）的卡：撤下 img 换占位，不留浏览器裂图图标 */
const brokenResumeThumbs = ref(new Set<string>())

function onHeroPlay(item: StreamHeroItem) {
  pickerTitle.value = item.title
  pickerItemId.value = item.id
  pickerOpen.value = true
}

/* ---------- 原始响应 → 视图数据（网络与缓存共用同一套映射） ---------- */
function applyLatest(items: EmbyItem[] | undefined) {
  heroItems.value = (items || [])
    .filter((it) => it.BackdropImageTags?.length || it.ImageTags?.Primary)
    .slice(0, 5)
    .map((it) => ({
      id: it.Id,
      title: it.Name,
      meta: metaOf(it),
      rating: it.CommunityRating ?? null,
      backdrop: backdropUrl(it, 1600) || posterUrl(it, 1080),
      poster: posterUrl(it, 1080),
      overview: it.Overview || '',
    }))
}
function applyResume(res: { items: PortalResumeItem[] } | undefined) {
  resumeItems.value = res?.items || []
}
function applyNextUp(items: EmbyItem[] | undefined) {
  nextUpItems.value = items || []
}
/* 下一集卡三行（录屏 f047/f056 形态）：剧名 / 「下一集 · Sx Ex · 集名」/ 时长 */
function nextUpTitle(m: EmbyItem): string {
  return m.SeriesName || m.Name
}
function nextUpSub(m: EmbyItem): string {
  const parts: string[] = ['下一集']
  if (m.ParentIndexNumber != null && m.IndexNumber != null) {
    parts.push(`S${m.ParentIndexNumber} E${m.IndexNumber}`)
  }
  if (m.Name && m.Name !== nextUpTitle(m)) parts.push(m.Name)
  return parts.join(' · ')
}
function nextUpDuration(m: EmbyItem): string {
  if (!m.RunTimeTicks) return ''
  const mins = Math.round(ticksToSeconds(m.RunTimeTicks) / 60)
  if (mins <= 0) return ''
  return mins >= 60 ? `${Math.floor(mins / 60)} 小时 ${mins % 60} 分钟` : `${mins} 分钟`
}
function nextUpImage(m: EmbyItem): string {
  return backdropUrl(m, 640) || posterUrl(m, 640)
}
/** 下一集卡图加载失败的卡：撤下 img 换占位（与继续观看同口径） */
const brokenNextUpThumbs = ref(new Set<string>())
function applySections(res: { sections: HomeSection[] } | undefined) {
  const out: RowEntry[] = []
  for (const sec of res?.sections || []) {
    if (sec.key === 'continue_watching') continue
    const items = (sec.items || []) as Array<{
      guid?: string
      id?: number | string
      name: string
      production_year?: number | null
      poster_url?: string | null
      poster_blur_hash?: string | null
    }>
    if (!items.length) continue
    out.push({
      key: `sec-${sec.key}`,
      status: 'ready',
      row: {
        key: `sec-${sec.key}`,
        title: sec.title,
        count: null,
        items: items.slice(0, 14).map((it): PosterRowData['items'][number] => ({
          id: String(it.guid || it.id || ''),
          title: it.name,
          meta: it.production_year ? String(it.production_year) : '',
          rating: null,
          image: it.poster_url ? imageAuthUrl(it.poster_url, 520) : '',
          blurHash: it.poster_blur_hash ?? null,
        })).filter((it) => it.id),
      },
    })
  }
  sectionRows.value = out
}
function buildViewRow(
  view: EmbyItem,
  res: { Items: EmbyItem[]; TotalRecordCount: number },
): PosterRowData | null {
  const items = (res.Items || []).map(toPoster)
  if (!items.length) return null
  return {
    key: `view-${view.Id}`,
    title: view.Name,
    count: res.TotalRecordCount || null,
    moreTo:
      view.CollectionType === 'movies'
        ? '/library/movies'
        : view.CollectionType === 'tvshows'
          ? '/library/series'
          : undefined,
    items,
  }
}
function applyViewRow(view: EmbyItem, res: { Items: EmbyItem[]; TotalRecordCount: number }) {
  const key = `view-${view.Id}`
  const entry = viewRows.value.find((r) => r.key === key)
  const row = buildViewRow(view, res)
  if (entry) {
    entry.row = row
    entry.status = 'ready'
    entry.view = view
    entry.title = view.Name
  } else {
    /* 静默刷新 / 缓存画完后的新库：直接以 ready 落位，不闪骨架 */
    viewRows.value.push({ key, status: 'ready', row, view, title: view.Name })
  }
}

/* ---------- 分腿加载：每条腿独立 settle、独立落画 ----------
   silent = 保活切回 / 缓存秒画后的后台刷新：不重置状态、不闪骨架，
   失败保留已有数据（状态已是 ready 时不降级成 error）。 */
let loadSeq = 0
let loadInFlight = false
let lastLoadedAt = 0

async function load(opts?: { silent?: boolean }) {
  if (loadInFlight) return
  loadInFlight = true
  const silent = !!opts?.silent
  const my = ++loadSeq
  if (!silent) {
    heroStatus.value = 'pending'
    resumeStatus.value = 'pending'
    nextUpStatus.value = 'pending'
    sectionsStatus.value = 'pending'
    viewsStatus.value = 'pending'
    sectionRows.value = []
    viewRows.value = []
  }
  const raw: HomeRawData = {}
  let settledLegs = 0
  const legDone = () => {
    settledLegs += 1
    if (settledLegs === 5 && my === loadSeq) {
      loadInFlight = false
      lastLoadedAt = Date.now()
      writeHomeCache(raw)
    }
  }

  // Hero（Latest）
  void (async () => {
    try {
      const items = await fetchHome(() => embyProtocol.getLatest(12, { timeout: HOME_TIMEOUT_MS }))
      if (my !== loadSeq) return
      raw.latest = items
      applyLatest(items)
      heroStatus.value = 'ready'
    } catch {
      if (my === loadSeq && heroStatus.value !== 'ready') heroStatus.value = 'error'
    } finally {
      if (my === loadSeq) legDone()
    }
  })()

  // 继续观看
  void (async () => {
    try {
      const res = await fetchHome(() => embyApi.getResume(12, { timeout: HOME_TIMEOUT_MS }))
      if (my !== loadSeq) return
      raw.resume = res
      applyResume(res)
      resumeStatus.value = 'ready'
    } catch {
      if (my === loadSeq && resumeStatus.value !== 'ready') resumeStatus.value = 'error'
    } finally {
      if (my === loadSeq) legDone()
    }
  })()

  // 下一集（协议口 NextUp）
  void (async () => {
    try {
      const items = await fetchHome(() => embyProtocol.getNextUp(12, { timeout: HOME_TIMEOUT_MS }))
      if (my !== loadSeq) return
      raw.nextUp = items
      applyNextUp(items)
      nextUpStatus.value = 'ready'
    } catch {
      if (my === loadSeq && nextUpStatus.value !== 'ready') nextUpStatus.value = 'error'
    } finally {
      if (my === loadSeq) legDone()
    }
  })()

  // 首页分区
  void (async () => {
    try {
      const res = await fetchHome(() => embyApi.getHomeSections({ timeout: HOME_TIMEOUT_MS }))
      if (my !== loadSeq) return
      raw.sections = res
      applySections(res)
      sectionsStatus.value = 'ready'
    } catch {
      if (my === loadSeq && sectionsStatus.value !== 'ready') sectionsStatus.value = 'error'
    } finally {
      if (my === loadSeq) legDone()
    }
  })()

  // 逐库行：先拿 Views，再逐库拉 items（每库独立 settle、独立落画 / 独立重试）
  void (async () => {
    try {
      const views = await fetchHome(() => embyProtocol.getViews({ timeout: HOME_TIMEOUT_MS }))
      if (my !== loadSeq) return
      raw.views = views
      raw.viewItems = {}
      const viewList = (views || []).slice(0, 8)
      if (!silent) {
        viewRows.value = viewList.map(
          (view): RowEntry => ({
            key: `view-${view.Id}`,
            status: 'pending',
            row: null,
            view,
            title: view.Name,
          }),
        )
      }
      await Promise.allSettled(
        viewList.map(async (view) => {
          try {
            const res = await fetchHome(() =>
              embyProtocol.getItems({
                parentId: view.Id,
                includeTypes: ['Movie', 'Series'],
                sortBy: 'DateCreated',
                sortOrder: 'Descending',
                limit: 14,
                timeout: HOME_TIMEOUT_MS,
              }),
            )
            if (my !== loadSeq) return
            if (raw.viewItems) raw.viewItems[view.Id] = res
            applyViewRow(view, res)
          } catch {
            if (my !== loadSeq) return
            const entry = viewRows.value.find((r) => r.key === `view-${view.Id}`)
            if (entry && entry.status !== 'ready') entry.status = 'error'
          }
        }),
      )
      if (my !== loadSeq) return
      if (silent) {
        /* 静默刷新收尾：已下线的库行撤掉，顺序按最新 Views 对齐 */
        const order = new Map<string, number>(viewList.map((v, i) => [`view-${v.Id}`, i] as const))
        viewRows.value = viewRows.value
          .filter((r) => order.has(r.key))
          .sort((a, b) => (order.get(a.key) ?? 0) - (order.get(b.key) ?? 0))
      }
      viewsStatus.value = 'ready'
    } catch {
      if (my === loadSeq && viewsStatus.value !== 'ready') viewsStatus.value = 'error'
    } finally {
      if (my === loadSeq) legDone()
    }
  })()
}

function reloadAll() {
  void load()
}

/* ---------- 行级重试（只重跑失败的那条腿 / 那一行） ---------- */
async function retryHero() {
  heroStatus.value = 'pending'
  try {
    const items = await fetchHome(() => embyProtocol.getLatest(12, { timeout: HOME_TIMEOUT_MS }))
    applyLatest(items)
    heroStatus.value = 'ready'
    patchHomeCache({ latest: items })
  } catch {
    heroStatus.value = 'error'
  }
}
async function retryResume() {
  resumeStatus.value = 'pending'
  try {
    const res = await fetchHome(() => embyApi.getResume(12, { timeout: HOME_TIMEOUT_MS }))
    applyResume(res)
    resumeStatus.value = 'ready'
    patchHomeCache({ resume: res })
  } catch {
    resumeStatus.value = 'error'
  }
}
async function retryNextUp() {
  nextUpStatus.value = 'pending'
  try {
    const items = await fetchHome(() => embyProtocol.getNextUp(12, { timeout: HOME_TIMEOUT_MS }))
    applyNextUp(items)
    nextUpStatus.value = 'ready'
    patchHomeCache({ nextUp: items })
  } catch {
    nextUpStatus.value = 'error'
  }
}
async function retrySections() {
  sectionsStatus.value = 'pending'
  try {
    const res = await fetchHome(() => embyApi.getHomeSections({ timeout: HOME_TIMEOUT_MS }))
    applySections(res)
    sectionsStatus.value = 'ready'
    patchHomeCache({ sections: res })
  } catch {
    sectionsStatus.value = 'error'
  }
}
async function retryViews() {
  /* 列表腿整体重跑：走一次非静默 load（其余腿已 ready 的数据会被重新
     拉取并覆盖为最新，行为与整页重试一致但不撤已有画面） */
  viewsStatus.value = 'pending'
  viewRows.value = viewRows.value.filter((r) => r.status === 'ready')
  try {
    const views = await fetchHome(() => embyProtocol.getViews({ timeout: HOME_TIMEOUT_MS }))
    const viewList = (views || []).slice(0, 8)
    const pending = viewList.filter(
      (v) => !viewRows.value.some((r) => r.key === `view-${v.Id}` && r.status === 'ready'),
    )
    for (const view of pending) {
      viewRows.value.push({
        key: `view-${view.Id}`,
        status: 'pending',
        row: null,
        view,
        title: view.Name,
      })
    }
    const viewItems: Record<string, { Items: EmbyItem[]; TotalRecordCount: number }> = {}
    await Promise.allSettled(
      pending.map(async (view) => {
        try {
          const res = await fetchHome(() =>
            embyProtocol.getItems({
              parentId: view.Id,
              includeTypes: ['Movie', 'Series'],
              sortBy: 'DateCreated',
              sortOrder: 'Descending',
              limit: 14,
              timeout: HOME_TIMEOUT_MS,
            }),
          )
          viewItems[view.Id] = res
          applyViewRow(view, res)
        } catch {
          const entry = viewRows.value.find((r) => r.key === `view-${view.Id}`)
          if (entry && entry.status !== 'ready') entry.status = 'error'
        }
      }),
    )
    viewsStatus.value = 'ready'
    patchHomeCache({ views, viewItems })
  } catch {
    viewsStatus.value = 'error'
  }
}
async function retryViewRow(entry: RowEntry) {
  if (!entry.view) return
  const view = entry.view
  entry.status = 'pending'
  try {
    const res = await fetchHome(() =>
      embyProtocol.getItems({
        parentId: view.Id,
        includeTypes: ['Movie', 'Series'],
        sortBy: 'DateCreated',
        sortOrder: 'Descending',
        limit: 14,
        timeout: HOME_TIMEOUT_MS,
      }),
    )
    entry.row = buildViewRow(view, res)
    entry.status = 'ready'
    const cur = readHomeCache()
    if (cur) {
      patchHomeCache({ viewItems: { ...(cur.data.viewItems || {}), [view.Id]: res } })
    }
  } catch {
    entry.status = 'error'
  }
}

/* ---------- 缓存秒画：先把缓存 DTO 按同一套映射落画 ---------- */
function paintFromCache(payload: HomeCachePayload) {
  const d = payload.data
  if (d.latest) {
    applyLatest(d.latest)
    heroStatus.value = 'ready'
    /* FE-24：缓存秒画后顺手预热首张 Hero 图——静默刷新会用同地址再渲染一遍，
       图先进浏览器缓存，替换时不再等网络（只预热运行时地址，不落任何存储） */
    const firstBackdrop = heroItems.value[0]?.backdrop
    if (firstBackdrop) {
      const pre = new Image()
      pre.src = firstBackdrop
    }
  }
  if (d.resume) {
    applyResume(d.resume)
    resumeStatus.value = 'ready'
  }
  if (d.nextUp) {
    applyNextUp(d.nextUp)
    nextUpStatus.value = 'ready'
  }
  if (d.sections) {
    applySections(d.sections)
    sectionsStatus.value = 'ready'
  }
  if (d.views) {
    viewRows.value = d.views.slice(0, 8).map((view) => {
      const res = d.viewItems?.[view.Id]
      return res
        ? {
            key: `view-${view.Id}`,
            status: 'ready' as LegStatus,
            row: buildViewRow(view, res),
            view,
            title: view.Name,
          }
        : {
            key: `view-${view.Id}`,
            status: 'pending' as LegStatus,
            row: null,
            view,
            title: view.Name,
          }
    })
    viewsStatus.value = viewRows.value.every((r) => r.status !== 'pending') ? 'ready' : 'pending'
  }
  lastLoadedAt = payload.ts
}

onMounted(() => {
  const cached = readHomeCache()
  if (cached) {
    /* SWR：缓存先秒画，后台静默刷新替换 */
    paintFromCache(cached)
    void load({ silent: true })
  } else {
    void load()
  }
})

/* 保活切回：数据还新鲜（< 5 分钟）就不重拉；过期才静默刷新，不闪骨架 */
onActivated(() => {
  if (loadInFlight) return
  if (lastLoadedAt && Date.now() - lastLoadedAt > HOME_REFRESH_TTL_MS) {
    void load({ silent: true })
  }
})
</script>

<template>
  <StreamShell>
    <!-- 加载中不渲染任何占位（骨架屏已按用户口径删除，2026-11-18）：
         五条腿各自数据到位各自出，失败给行级重试（不挡其他行） -->
    <div class="sl-content">
      <StreamHero v-if="heroItems.length" :items="heroItems" @play="onHeroPlay" />
      <div v-else-if="heroStatus === 'error' && !showFatalError" class="sl-rowerror">
        <span>推荐内容加载失败</span>
        <button type="button" class="sl-retry" @click="retryHero">重试</button>
      </div>

      <!-- 继续观看：16:9 卡约 340×191、圆角 12、无进度条（存档第 3 节）；
           录屏补充：标题带总数、卡面右上垃圾桶（隐藏）、进度文字行 -->
      <section v-if="resumeItems.length" class="sl-continue">
        <div class="sl-continue__head">
          <h2 class="sl-continue__title">
            继续观看 <span class="sl-continue__count">{{ resumeItems.length }} 部</span>
          </h2>
        </div>
        <div class="sl-continue__track">
          <RouterLink
            v-for="m in resumeItems"
            :key="m.id"
            class="sl-ccard"
            :to="{ name: 'media-detail', params: { id: m.id } }"
          >
            <span class="sl-ccard__thumb">
              <img
                v-if="resumeImage(m) && !brokenResumeThumbs.has(m.id)"
                :src="resumeImage(m)"
                alt=""
                loading="lazy"
                @error="brokenResumeThumbs.add(m.id)"
              />
              <Clapperboard
                v-else
                :size="30"
                :stroke-width="1.5"
                class="sl-ccard__fallback"
                aria-hidden="true"
              />
              <button
                type="button"
                class="sl-ccard__trash"
                :disabled="hidingId === m.id"
                aria-label="从继续观看移除"
                title="从继续观看移除"
                @click.prevent.stop="hideResume(m)"
              >
                <Trash2 :size="17" />
              </button>
              <button
                type="button"
                class="sl-ccard__play"
                aria-label="直接播放"
                title="直接播放"
                @click.prevent.stop="playResume(m)"
              >
                <Play :size="16" />
              </button>
            </span>
            <span class="sl-ccard__title">{{ resumeTitle(m) }}</span>
            <span class="sl-ccard__sub">{{ resumeSub(m) }}</span>
            <span v-if="resumeProgress(m)" class="sl-ccard__prog">{{ resumeProgress(m) }}</span>
          </RouterLink>
        </div>
      </section>
      <div v-if="resumeStatus === 'error' && !showFatalError" class="sl-rowerror">
        <span>继续观看加载失败</span>
        <button type="button" class="sl-retry" @click="retryResume">重试</button>
      </div>

      <section v-if="nextUpItems.length" class="sl-continue">
        <div class="sl-continue__head">
          <h2 class="sl-continue__title">
            下一集 <span class="sl-continue__count">{{ nextUpItems.length }} 部</span>
          </h2>
        </div>
        <div class="sl-continue__track">
          <RouterLink
            v-for="m in nextUpItems"
            :key="m.Id"
            class="sl-ccard"
            :to="{ name: 'media-detail', params: { id: m.SeriesId || m.Id } }"
          >
            <span class="sl-ccard__thumb">
              <img
                v-if="nextUpImage(m) && !brokenNextUpThumbs.has(m.Id)"
                :src="nextUpImage(m)"
                alt=""
                loading="lazy"
                @error="brokenNextUpThumbs.add(m.Id)"
              />
              <Clapperboard
                v-else
                :size="30"
                :stroke-width="1.5"
                class="sl-ccard__fallback"
                aria-hidden="true"
              />
              <button
                type="button"
                class="sl-ccard__trash"
                :disabled="hidingNextUpId === m.Id"
                aria-label="隐藏这部剧的下一集"
                title="隐藏这部剧的下一集"
                @click.prevent.stop="hideNextUp(m)"
              >
                <Trash2 :size="17" />
              </button>
              <button
                type="button"
                class="sl-ccard__play"
                aria-label="直接播放"
                title="直接播放"
                @click.prevent.stop="playNextUp(m)"
              >
                <Play :size="16" />
              </button>
            </span>
            <span class="sl-ccard__title">{{ nextUpTitle(m) }}</span>
            <span class="sl-ccard__sub">{{ nextUpSub(m) }}</span>
            <span v-if="nextUpDuration(m)" class="sl-ccard__prog">{{ nextUpDuration(m) }}</span>
          </RouterLink>
        </div>
      </section>
      <div v-if="nextUpStatus === 'error' && !showFatalError" class="sl-rowerror">
        <span>下一集加载失败</span>
        <button type="button" class="sl-retry" @click="retryNextUp">重试</button>
      </div>

      <!-- 分区行：失败给行级重试 -->
      <template v-if="sectionsStatus === 'ready'">
        <template v-for="entry in sectionRows" :key="entry.key">
          <StreamRow
            v-if="entry.row"
            :title="entry.row.title"
            :count="entry.row.count"
            :more-to="entry.row.moreTo"
          >
            <StreamPosterCard
              v-for="item in entry.row.items"
              :key="item.id"
              :title="item.title"
              :meta="item.meta"
              :rating="item.rating"
              :image="item.image"
              :blur-hash="item.blurHash ?? null"
              :to="`/media/${item.id}`"
            />
          </StreamRow>
        </template>
      </template>
      <div v-if="sectionsStatus === 'error' && !showFatalError" class="sl-rowerror">
        <span>分区内容加载失败</span>
        <button type="button" class="sl-retry" @click="retrySections">重试</button>
      </div>

      <!-- 逐库行：每库一行，各自内容 / 重试 -->
      <template v-for="entry in viewRows" :key="entry.key">
        <StreamRow
          v-if="entry.status === 'ready' && entry.row"
          :title="entry.row.title"
          :count="entry.row.count"
          :more-to="entry.row.moreTo"
        >
          <StreamPosterCard
            v-for="item in entry.row.items"
            :key="item.id"
            :title="item.title"
            :meta="item.meta"
            :rating="item.rating"
            :image="item.image"
            :blur-hash="item.blurHash ?? null"
            :to="`/media/${item.id}`"
          />
        </StreamRow>
        <div v-else-if="entry.status === 'error' && !showFatalError" class="sl-rowerror">
          <span>「{{ entry.title }}」加载失败</span>
          <button type="button" class="sl-retry" @click="retryViewRow(entry)">重试</button>
        </div>
      </template>
      <div v-if="viewsStatus === 'error' && !showFatalError" class="sl-rowerror">
        <span>片库列表加载失败</span>
        <button type="button" class="sl-retry" @click="retryViews">重试</button>
      </div>

      <!-- 有失败且无内容才出整页错误态 -->
      <div v-if="showFatalError" class="sl-error">
        片库暂时没有拉到内容<br />
        <button type="button" class="sl-retry" @click="reloadAll">重试</button>
      </div>
      <!-- 五腿全部成功但库里没内容：空库空态（不是失败，不给重试，给去处） -->
      <div v-if="showEmptyLibrary" class="sl-error">
        片库里暂时还没有内容<br />
        <span class="sl-empty__hint">先去分类里逛逛，或者求一部想看的片</span><br />
        <RouterLink to="/library/movies" class="sl-retry sl-empty__link">逛逛分类</RouterLink>
        <RouterLink to="/want" class="sl-retry sl-empty__link">去求片</RouterLink>
      </div>
      <div style="height: 40px"></div>
    </div>

    <PlayerSchemeSheet v-model:open="pickerOpen" :title="pickerTitle" :item-id="pickerItemId" />
  </StreamShell>
</template>

<style scoped>
/* 内容不做整块入场淡入：0.45s 的半透明中间帧会被看成封面重影
   （2026-11-13 录屏逐帧实证），骨架→内容直接切换。
   契约 scripts/check_no_ghost_entrance.py 守住，不许加回。 */
.sl-continue {
  margin-top: 8px;
}
.sl-continue__head {
  padding: 0 clamp(16px, 5vw, 96px);
}
.sl-continue__title {
  margin: 0;
  font-size: 29px;
  font-weight: var(--ax-fw-extrabold);
  color: var(--ax-s-text);
}
.sl-continue__track {
  display: flex;
  /* 卡间距：友站真机截图实测约 12（初版 20 偏空） */
  gap: 12px;
  margin-top: 18px;
  padding: 0 clamp(16px, 5vw, 96px) 8px;
  overflow-x: auto;
  scrollbar-width: none;
  /* 两端渐隐：与海报横滑行同口径（mask 淡出到页面底色） */
  -webkit-mask-image: linear-gradient(to right, transparent 0, #000 36px, #000 calc(100% - 36px), transparent 100%);
  mask-image: linear-gradient(to right, transparent 0, #000 36px, #000 calc(100% - 36px), transparent 100%);
}
.sl-continue__track::-webkit-scrollbar {
  display: none;
}
.sl-ccard {
  flex: 0 0 340px;
  width: 340px;
  text-decoration: none;
  color: var(--ax-s-text);
  /* 按压微反馈（2026-12-04 动效第二批）：全站按压令牌 0.97 / micro
     0.15s / spring，独立 scale 属性；:active 按下即生效。卡内垃圾桶/
     播放钮被按时整卡同缩（:active 冒泡到祖先链接），量级小、可接受 */
  transition: scale var(--ax-press-dur) var(--ax-ease-spring);
}
.sl-ccard:active {
  scale: var(--ax-press-scale);
}
@media (prefers-reduced-motion: reduce) {
  .sl-ccard {
    transition: none;
  }
}
.sl-ccard__thumb {
  position: relative;
  display: block;
  aspect-ratio: 16 / 9;
  border-radius: 12px;
  overflow: hidden;
  background: var(--ax-s-card-soft);
}
/* 卡面右上垃圾桶（录屏形态）：半透明深色圆钮，Ø 按 f047 量测收至 34 */
.sl-ccard__trash {
  position: absolute;
  top: 8px;
  right: 8px;
  width: 34px;
  height: 34px;
  border: none;
  border-radius: 50%;
  background: rgba(0, 0, 0, 0.45);
  color: #ffffff;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
}
.sl-ccard__trash:disabled {
  opacity: 0.5;
}
/* 卡面左下直达播放钮（FE-21）：与垃圾桶同模的半透明深色圆钮 */
.sl-ccard__play {
  position: absolute;
  left: 8px;
  bottom: 8px;
  width: 34px;
  height: 34px;
  border: none;
  border-radius: 50%;
  background: rgba(0, 0, 0, 0.45);
  color: #ffffff;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
}
.sl-continue__count {
  font-size: 14px;
  font-weight: var(--ax-fw-regular);
  color: var(--ax-s-text-2);
}
.sl-ccard__prog {
  display: block;
  margin-top: 2px;
  font-size: 13px;
  color: var(--ax-s-text-2);
}
.sl-ccard__thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}
/* 无图 / 加载失败占位（与详情页、海报卡同款 Clapperboard，居中落在底色上） */
.sl-ccard__fallback {
  position: absolute;
  inset: 0;
  margin: auto;
  color: var(--ax-s-text-2);
}
.sl-ccard__title {
  display: block;
  margin-top: 12px;
  font-size: 17px;
  font-weight: var(--ax-fw-bold);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.sl-ccard__sub {
  display: block;
  margin-top: 3px;
  font-size: 14px;
  color: var(--ax-s-text-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.sl-error {
  margin: 60px clamp(16px, 5vw, 96px);
  font-size: 15px;
  color: var(--ax-s-text-2);
  text-align: center;
}
.sl-retry {
  margin-top: 12px;
  padding: 8px 22px;
  border-radius: 999px;
  border: 1px solid var(--ax-s-border);
  background: var(--ax-s-pill-active-bg);
  color: var(--ax-s-text);
  font-size: 14px;
  cursor: pointer;
}
/* 空库空态（FE-04）：引导文案小一档，动作用链接胶囊（与 .sl-retry 同形） */
.sl-empty__hint {
  font-size: 13.5px;
}
.sl-empty__link {
  display: inline-block;
  margin-right: 10px;
  text-decoration: none;
}
/* 渐进渲染：行级错误（单条腿失败时只占自己那一行，不再整页遮挡） */
.sl-rowerror {
  margin: 26px clamp(16px, 5vw, 96px) 0;
  display: flex;
  align-items: center;
  gap: 12px;
  font-size: 14px;
  color: var(--ax-s-text-2);
}
.sl-rowerror .sl-retry {
  margin-top: 0;
}
@media (max-width: 767px) {
  .sl-rowerror {
    margin-left: 16px;
    margin-right: 16px;
  }
}
@media (max-width: 767px) {
  /* 内容左右内距：友站实测 16（clamp 在 390 宽下给 19.5，偏大） */
  .sl-continue__head {
    padding: 0 16px;
  }
  .sl-continue__track {
    padding: 0 16px 8px;
  }
  .sl-continue__title {
    font-size: 22px;
  }
  /* D2-06 复核：录屏帧实测原站继续观看卡约占屏宽 55%（≈216pt@390），取 220 */
  .sl-ccard {
    flex-basis: 220px;
    width: 220px;
  }
  /* 字号收小一号（2026-11-15 逐帧核查，f047 量级）：卡标题 15 / 副行 13 /
     进度行 12.5（此前 17/14/13 全面偏大一号）；下一集卡共用同组类名同口径 */
  .sl-ccard__title {
    font-size: 15px;
  }
  .sl-ccard__sub {
    font-size: 13px;
  }
  .sl-ccard__prog {
    font-size: 12.5px;
  }
}
</style>
