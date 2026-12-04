import axios, { type AxiosRequestConfig } from 'axios'
import { toUserMessage } from '@/utils/toUserMessage'
import { getEmbyApiKey, setEmbyApiKey } from '@/api/imageKey'

// 使用空 baseURL，让请求自动适配当前域名（前后端同源部署）
const api = axios.create({
  baseURL: '',
  timeout: 30000,
  headers: {
    'Content-Type': 'application/json',
  },
})

// ==================== Token 存取 ====================

export const tokenStore = {
  get access() {
    return localStorage.getItem('access_token')
  },
  get refresh() {
    return localStorage.getItem('refresh_token')
  },
  set(access: string, refresh?: string) {
    localStorage.setItem('access_token', access)
    if (refresh) localStorage.setItem('refresh_token', refresh)
  },
  clear() {
    localStorage.removeItem('access_token')
    localStorage.removeItem('refresh_token')
    localStorage.removeItem('user')
  },
}

// ==================== 请求拦截器 ====================

api.interceptors.request.use(
  (config) => {
    const token = tokenStore.access
    if (token) {
      config.headers.Authorization = `Bearer ${token}`
    }
    return config
  },
  (error) => Promise.reject(error)
)

// ==================== 401 自动刷新（refresh token 轮换） ====================

let isRefreshing = false
let refreshSubscribers: Array<(token: string) => void> = []
let refreshRejectSubscribers: Array<(error: unknown) => void> = []

function subscribeTokenRefresh(cb: (token: string) => void) {
  refreshSubscribers.push(cb)
}

function subscribeTokenRefreshFailure(cb: (error: unknown) => void) {
  refreshRejectSubscribers.push(cb)
}

function onRefreshed(newToken: string) {
  refreshSubscribers.forEach((cb) => cb(newToken))
  refreshSubscribers = []
  refreshRejectSubscribers = []
}

function onRefreshFailed(error: unknown) {
  refreshRejectSubscribers.forEach((cb) => cb(error))
  refreshSubscribers = []
  refreshRejectSubscribers = []
}

function forceLogout() {
  tokenStore.clear()
  // 旧版佩戴徽章只存浏览器本地（键 aetrix_worn_badge_v1）：会话被踢/过期换号时不清掉，
  // 下一个登录的账号进装备库会把上一个账号的佩戴记录迁移进自己账号（#900 一次性迁移逻辑）。
  // logout() 已清，这里对齐——#900「换号不串」才算闭环。
  try { localStorage.removeItem('aetrix_worn_badge_v1') } catch { /* 隐私模式忽略 */ }
  // 用户端只有 /login 一个登录页（没有 /m/* 这套移动端路由），
  // 所以已过期会话必须送到 /login，否则会落到 catch-all 的 404 页
  const currentPath = window.location.pathname
  const isLoginPage = currentPath === '/login'
  if (!isLoginPage) {
    window.location.href = '/login'
  }
}

api.interceptors.response.use(
  (response) => {
    const res = response.data
    // 后端统一返回 JSON；兼容 { code: 200, data } 包装与裸数据
    if (res && typeof res === 'object' && 'code' in res && res.code === 200 && 'data' in res) {
      return res.data
    }
    return res
  },
  async (error) => {
    const originalRequest = error?.config
    // Batch G：拦截器即翻译点 —— 把人话文案挂到 error.userMessage 上，供调用方
    // `toast.error(err.userMessage ?? toUserMessage(err))` 使用；不新增任何全局提示，
    // 不改变原有 reject 行为（保持调用方原有静默/日志/弹窗逻辑）。
    if (error && !(error as { userMessage?: string }).userMessage) {
      ;(error as { userMessage?: string }).userMessage = toUserMessage(error)
    }
    if (!originalRequest) {
      return Promise.reject(error)
    }

    if (error.response?.status === 401 && !originalRequest._retry) {
      const isAuthRequest =
        originalRequest?.url?.includes('/api/user/auth/login') ||
        originalRequest?.url?.includes('/api/user/auth/register') ||
        originalRequest?.url?.includes('/api/user/auth/refresh')

      if (isAuthRequest) {
        return Promise.reject(error)
      }

      const refreshToken = tokenStore.refresh
      if (!refreshToken) {
        forceLogout()
        return Promise.reject(error)
      }

      if (isRefreshing) {
        return new Promise((resolve, reject) => {
          subscribeTokenRefresh((newToken: string) => {
            if (originalRequest.headers) {
              originalRequest.headers.Authorization = `Bearer ${newToken}`
            }
            // 排队重放也只许重试一次：否则新票据若仍被拒会无限循环刷新
            originalRequest._retry = true
            resolve(api(originalRequest))
          })
          subscribeTokenRefreshFailure((refreshError) => {
            reject(refreshError)
          })
        })
      }

      isRefreshing = true
      originalRequest._retry = true

      try {
        const res = await axios.post('/api/user/auth/refresh', { refresh_token: refreshToken })
        const data = res.data
        if (!data?.access_token) {
          throw new Error('refresh token response missing access_token')
        }
        tokenStore.set(data.access_token, data.refresh_token)
        onRefreshed(data.access_token)
        if (originalRequest.headers) {
          originalRequest.headers.Authorization = `Bearer ${data.access_token}`
        }
        return api(originalRequest)
      } catch (refreshError) {
        onRefreshFailed(refreshError)
        forceLogout()
        // Batch G：刷新失败的错误同样带上人话文案（此时登录页会接管展示）
        if (refreshError && !(refreshError as { userMessage?: string }).userMessage) {
          ;(refreshError as { userMessage?: string }).userMessage = toUserMessage(refreshError)
        }
        return Promise.reject(refreshError)
      } finally {
        isRefreshing = false
      }
    }

    // TG 绑定门禁：后端 403 + TG_NOT_BOUND → 全局事件，App.vue 统一引导去绑定
    if (error.response?.status === 403 && !originalRequest._tgNotified) {
      const detail = error.response?.data?.detail
      const code = detail && typeof detail === 'object' ? (detail as { code?: string }).code : null
      if (code === 'TG_NOT_BOUND') {
        originalRequest._tgNotified = true
        window.dispatchEvent(new CustomEvent('tg-not-bound', {
          detail: { message: (detail as { message?: string })?.message || '该功能需要绑定 Telegram，防小号，1 分钟搞定' },
        }))
      }
    }

    return Promise.reject(error)
  }
)

export default api

// ==================== 认证 API（backend/api/emby_portal.py） ====================

/** 白名单专属身份：创世编号 + 固定专属称号 + 展示标签（No.N）；非白名单为 null，个人页不渲染 */
export interface WhitelistIdentity {
  serial: number
  title: string
  label: string
}

export interface AuthUser {
  id: number
  /** 公开 ID（2026-11-15）：用户侧展示/复制用它，不再露数字 id；
   * 存量未回填或老会话未刷新资料时缺失，展示侧回落不显示 */
  public_id?: string | null
  username: string
  email?: string | null
  is_vip: boolean
  is_active: boolean
  /** 管理员：用户端据此显示「管理后台」入口（两端同源同 JWT，无需二次登录） */
  is_staff?: boolean
  /** 付费墙是否开启：开启且非会员时播放会被拦截 */
  subscription_required?: boolean
  /** 白名单专属身份（创世编号+专属称号）；非白名单为 null */
  whitelist_identity?: WhitelistIdentity | null
  /** 家庭子账号（2026-11-15）：本号是子账号时为 true，订阅/流量/门禁
   * 按主账号算；前端据此显示「家庭子账号」标识并隐藏购买类入口 */
  is_sub_account?: boolean
  /** 主账号用户名（仅子账号有值） */
  parent_username?: string | null
  created_at?: string | null
}

export interface AuthResponse {
  access_token: string
  refresh_token: string
  token_type: string
  expires_in: number
  user: AuthUser
}

/** 本人登录记录条目（后端字段白名单：时间/IP/地区/设备/成败/类别） */
export interface LoginHistoryItem {
  created_at: string | null
  ip: string | null
  region: string
  user_agent: string | null
  success: boolean
  reason: string | null
  reason_label: string
}

export interface LoginHistoryResponse {
  total: number
  items: LoginHistoryItem[]
}

export const authApi = {
  login: (data: { username: string; password: string; totp_code?: string }) =>
    api.post<never, AuthResponse>('/api/user/auth/login', data),

  register: (data: { username: string; password: string; email?: string; invitation_code?: string; trial_code?: string }) =>
    api.post<never, AuthResponse>('/api/user/auth/register', data),

  /** bot 一键免密登录：用一次性 token 换登录态 */
  tgLogin: (data: { token: string }) =>
    api.post<never, AuthResponse>('/api/user/auth/tg-login', data),

  getCurrentUser: () => api.get<never, AuthUser>('/api/user/auth/me'),

  /** 前台「管理后台」入口（仅管理员）：凭前台会话换一次性交接地址，
   * 跳过去后管理端用 60 秒交换码换正式管理员会话（免密直进） */
  adminHandoff: () => api.post<never, { url: string }>('/api/user/auth/admin-handoff'),

  logout: () => api.post('/api/user/auth/logout'),

  changePassword: (data: { old_password: string; new_password: string; email_code?: string }) =>
    api.post('/api/user/auth/change-password', data),

  /** G-53 改密发码：向恢复邮箱发 6 位验证码；无邮箱账号回 400 明示 password_only */
  sendChangePasswordCode: () =>
    api.post<never, { success: boolean; verification: string; email_masked: string; expires_in: number }>(
      '/api/user/auth/change-password/send-code',
    ),

  /** G-54 换邮箱发码：先验当前密码，再向新邮箱发 6 位验证码 */
  sendChangeEmailCode: (data: { current_password: string; new_email: string }) =>
    api.post<never, { success: boolean; email_masked: string; expires_in: number }>(
      '/api/user/auth/change-email/send-code', data,
    ),

  /** G-54 更换恢复邮箱：当前密码＋新邮箱验证码确认，后端同时通知旧邮箱 */
  changeEmail: (data: { current_password: string; new_email: string; code: string }) =>
    api.post<never, { success: boolean; email: string; email_masked: string }>(
      '/api/user/auth/change-email', data,
    ),

  /** 本人登录记录（只读，只查自己，分页倒序） */
  getLoginHistory: (params?: { limit?: number; offset?: number }) =>
    api.get<never, LoginHistoryResponse>('/api/user/auth/login-history', { params }),
}

// ==================== 站点品牌（能力：站点与品牌，backend/api/site.py） ====================

export interface Branding {
  site_name: string
  logo_url: string
  theme_color: string
  seo_title: string
  seo_description: string
  seo_keywords: string
}

export const brandingApi = {
  /** 公开端点：站名 / Logo / 主题色 / SEO（不含任何凭据） */
  get: () => api.get<never, Branding>('/api/site/branding'),
}

// ==================== 官网社区渠道（能力：官网社区渠道，backend/api/site.py） ====================

export interface CommunityChannel {
  title: string
  subtitle: string
  url: string
  /** 图标种类：bell / users / bot / message / send / globe */
  icon: string
}

export interface CommunityLinks {
  /** 文档外链地址（未配置时为空串，前端不渲染文档行） */
  docs_url: string
  /** 要显示的社区渠道卡片（未配/关闭的格子不在列表里） */
  channels: CommunityChannel[]
}

export const communityApi = {
  /** 公开端点：文档外链 + 社区渠道（只含要显示的项，不含任何凭据） */
  get: () => api.get<never, CommunityLinks>('/api/site/community'),
}

// ==================== 官网菜单抽屉（backend/api/site.py） ====================

export interface SiteDrawerNavItem {
  /** 图标种类：home / tag / book / bell / users / bot / message / send / globe / login */
  icon: string
  label: string
  /** 站内路径（/ 开头）或 http(s) 外链 */
  url: string
  /** 是否外链（新标签打开并带外链小图标） */
  external: boolean
}

export interface SiteDrawerChannel {
  icon: string
  title: string
  subtitle: string
  url: string
}

export interface SiteDrawer {
  /** 导航项（只含启用且链接合法的项，顺序即显示顺序） */
  nav_items: SiteDrawerNavItem[]
  /** 渠道分组标题（管理员可改，可为空串 = 不显示标题行） */
  channels_title: string
  /** 社区渠道卡片（空数组 = 整个分组不渲染） */
  channels: SiteDrawerChannel[]
  /** 底部按钮；url 为空串 = 内置入口（按登录态跳概览/登录页）；null = 不渲染 */
  cta: { label: string; url: string } | null
}

export const siteDrawerApi = {
  /** 公开端点：官网落地页菜单抽屉的全部内容（后台「官网菜单抽屉」配置） */
  get: () => api.get<never, SiteDrawer>('/api/site/drawer'),
}

export interface PrivacyPolicy {
  /** 后台保存的正文（Markdown）；空串 = 未配，页面回落内置正文 */
  markdown: string
  has_custom: boolean
}

export const privacyPolicyApi = {
  /** 公开端点：隐私政策正文（后台「系统设置 → 隐私政策」配置） */
  get: () => api.get<never, PrivacyPolicy>('/api/site/privacy-policy'),
}

// ==================== 官网片库数字（backend/api/site.py） ====================

export interface LibraryStats {
  /** 影视作品（电影 + 剧集，ORM 可见口径） */
  works: number
  /** 剧集单集 */
  episodes: number
  /** 条目总计（全部类型） */
  total_items: number
  /** 启用的媒体库数 */
  libraries: number
}

export const libraryStatsApi = {
  /** 公开端点：官网首页片库数据行（后端缓存 10 分钟，回全 0 表示后端故障兜底） */
  get: () => api.get<never, LibraryStats>('/api/site/library-stats'),
}

// ==================== 官网落地页文案（backend/api/site.py） ====================

export interface LandingSpec {
  value: string
  sub: string
}

export interface LandingPoint {
  title: string
  text: string
}

export interface LandingCard {
  eyebrow: string
  title_lines: string[]
  desc: string
  chips: string[]
  points: LandingPoint[]
}

export interface LandingContent {
  hero: {
    title_lines: string[]
    /** 副文案轮换（至少 1 条） */
    subs: string[]
    scroll_hint: string
    /** 规格 chip（图标按位序固定，文案可配，最多 4 条） */
    specs: LandingSpec[]
  }
  partners: {
    eyebrow: string
    /** 平台名单（顺序即显示顺序；空数组 = 整行不渲染） */
    names: string[]
  }
  devices: {
    eyebrow: string
    title_lines: string[]
    sub: string
    marquee_clients: string[]
    marquee_specs: string[]
  }
  showcase: {
    cinema: { eyebrow: string; title: string; sub: string }
    audio: { eyebrow: string; title: string; sub: string }
  }
  essentials: {
    eyebrow: string
    title: string
    sub: string
    /** 卖点卡恒 3 张（版式固定，只改文案） */
    cards: LandingCard[]
  }
}

export const landingApi = {
  /** 公开端点：官网落地页整份文案（后台「官网内容」页配置，未配时后端下发默认 = 现行写死文案） */
  get: () => api.get<never, LandingContent>('/api/site/landing'),
}
// ==================== 自建 Emby 门户 API（backend/emby_server/portal.py） ====================

/** 一个服下的一条播放线路（账号卡下发；配额按线路计） */
export interface AccountLineCard {
  id: number
  /** 所属大类：线路自己的分类（如「国际线路」），不是服名 */
  category?: string
  /** 线路名（如「主线路」「副线路」，管理员可改） */
  name: string
  url: string
  /** 主线路（同服启用线路里排第一条）；其余为副线路 */
  is_primary: boolean
  /** 线路流量配额已用尽（后端已做全线用尽回落：全用尽时恒 false）；
   *  true 时显示「暂停服务」且不可选，网页播放器自动避开 */
  quota_exhausted?: boolean
}

/** 一个「服」的连接信息与会员状态（多服运营：同一个面板下可以有几个独立的服） */
export interface AccountRealmCard {
  id: number
  name: string
  slug: string
  base_url: string
  mode: string
  external: boolean
  subscribed: boolean
  end_date: string | null
  /** 后端统一口径算好的剩余天数（与「我的」页 days_left 同公式）；前端直接用，不自算 */
  days_left?: number | null
  plan_name: string
  is_default: boolean
  /** 该服的查看权限（没权限时 base_url 置空） */
  view_granted?: boolean
  /** 这个服下的线路清单（主线路在前，已按用户套餐大类过滤）；没查看权限时为空 */
  lines?: AccountLineCard[]
  /** 主线路的配额用尽标记（口径同 lines[].quota_exhausted） */
  quota_exhausted?: boolean
}

/** Emby 账号/线路查看权限（没权限时地址类字段置空不下发） */
export interface ViewPermission {
  granted: boolean
  /** 放行来源：subscription＝订阅/团队资格放行 / null＝未放行 */
  source?: 'subscription' | null
}

export interface AccountCard {
  server_id: string
  server_name: string
  base_url: string
  /** 账号统一后下发的就是网站用户名；没查看权限时为空串。 */
  emby_username: string
  /** 明文永不下发，恒为 null */
  emby_password: null
  has_password: boolean
  import_schemes: Record<string, string>
  /** 查看权限（没权限时 base_url/import_schemes/emby_username 置空） */
  view_permission?: ViewPermission
  /** 当前卡片对应的服（顶层字段是它的口径，兼容老前端） */
  realm_id?: number | null
  realm_name?: string
  /** 该服是否允许下载 */
  allow_download?: boolean
  /** 我在这几个服各自的地址与会员（多服时客户端该连哪台一目了然） */
  realms?: AccountRealmCard[]
  /** 当前卡对应服的主线路配额是否已用尽（口径同 realms[].quota_exhausted） */
  quota_exhausted?: boolean
  /** PA-036：图片端点鉴权后网页端拼图用的专用 Emby token（每次读卡轮换，
   *  没查看权限 / 外部模式为空串）；由 getAccountCard 同步进 imageKey 持有者 */
  emby_api_key?: string
}

export interface WatchStats {
  total_plays: number
  watched_items: number
  total_seconds: number
  recent: Array<{ item: string; type: string; device?: string; client?: string; at?: string | null }>
}

export interface PortalMediaItem {
  id: string
  name: string
  type: string
  year?: number | null
  rating?: number | null
  position_ticks?: number
  duration_ticks?: number
  progress?: number
  poster_url?: string | null
}

/**
 * 门户「继续观看」条目（/api/user/emby/resume）：电影一行；单集按剧聚合，
 * id / name 是剧的，episode_* 是最近在看的那一集。client / device 取自该条目
 * 最近一次播放会话（没有会话时为 null）。
 */
export interface PortalResumeItem extends PortalMediaItem {
  type: 'movie' | 'series' | string
  tmdb_id?: string | null
  last_played_at?: string | null
  client?: string | null
  device?: string | null
  episode_id?: string
  episode_name?: string | null
  season_number?: number | null
  episode_number?: number | null
  /** 剧名（单集聚合时后端明确给出，前端优先用它拼标题） */
  series_name?: string | null
}

/** 最近更新条目（游标分页口同形） */
export interface RecentAddedItem {
  id: number
  guid: string
  name: string
  item_type: string
  production_year?: number | null
  poster_url?: string | null
  /** BlurHash 占位（后端落盘时算出，未算/无图为 null） */
  poster_blur_hash?: string | null
  date_added?: string | null
}

/** 首页分区（/api/user/media-library/home/sections）：每分区保持各自供数形态，
    按 key 区分（continue_watching 是续看形，recently_updated 是条目形）。 */
export interface HomeSection {
  key: string
  title: string
  position: number
  items: PortalResumeItem[] | RecentAddedItem[]
}

/** 热搜词条（近 7 天聚合榜；count 是窗口内总次数） */
export interface HotSearchTerm {
  term: string
  count: number
}

/** 媒体库设置 · 主题（/api/user/media-library/settings）：key 稳定标识，title 展示名 */
export interface LibrarySettingsTheme {
  key: string
  title: string
}

/** 媒体库设置 · 集合行：visible 显隐，sort 排序权重（升序展示） */
export interface LibrarySettingsSection {
  key: string
  title: string
  visible: boolean
  sort: number
}

/** 媒体库设置整包：default_theme 是当前默认主题 key；sections 是该主题的集合清单 */
export interface LibrarySettings {
  default_theme: string
  themes: LibrarySettingsTheme[]
  sections: LibrarySettingsSection[]
}

/** 媒体库设置保存入参：主题 + 完整集合清单（key/visible/sort） */
export interface LibrarySettingsUpdate {
  default_theme: string
  sections: Array<Pick<LibrarySettingsSection, 'key' | 'visible' | 'sort'>>
}

/** 已藏的继续观看条目：取消藏的键是 item_guid（单集 guid / 电影 guid）。 */
export interface HiddenResumeItem {
  item_guid: string
  display_name: string
  display_type: string
  series_name?: string | null
  season_number?: number | null
  episode_number?: number | null
  poster_url?: string | null
  last_played_at?: string | null
}

/** 已藏的下一集条目：按剧关闭，取消藏的键是 episode_guid（被关那集）。 */
export interface HiddenNextUpItem {
  series_guid: string
  series_name: string
  episode_guid: string
  episode_name?: string | null
  season_number?: number | null
  episode_number?: number | null
  poster_url?: string | null
  dismissed_at?: string | null
}

/** 演职人员（收藏列表项；key 是人员键，name/image 是收藏当刻快照） */
export interface PortalPerson {
  key: string
  name: string
  image?: string | null
  tmdb_id?: string | null
}

/** 参演作品（人员详情页作品网格） */
export interface PortalPersonWork {
  id: string
  name: string
  type: string
  year?: number | null
  rating?: number | null
  poster_url?: string | null
  role?: string | null
}

/** 人员详情 */
export interface PortalPersonDetail {
  key: string
  name: string
  image?: string | null
  tmdb_id?: string | null
  is_favorite: boolean
  works: PortalPersonWork[]
}

/** 观看历史条目 */
export interface WatchHistoryItem {
  id: string
  name: string
  type: string
  year?: string | number | null
  poster_url?: string | null
  duration_ticks?: number | null
  position_ticks?: number | null
  played: boolean
  is_favorite: boolean
  play_count: number
  device?: string | null
  client?: string | null
  play_method?: string | null
  watched_at?: string | null
  /**
   * 单集观看记录按剧聚合后才有：点行进剧集详情并定位到该集。
   * 顶层只放 movie/series，单集只活在详情页内。
   */
  episode_id?: string | null
  episode_name?: string | null
  season_number?: number | null
  episode_number?: number | null
}

export interface WatchHistory {
  total: number
  unique_total: number
  items: WatchHistoryItem[]
}

/** 我的播放会话 */
export interface MyPlaybackSession {
  session_key: string
  item_id: string
  item: string
  item_type: string
  device?: string | null
  client?: string | null
  remote_addr?: string | null
  play_method?: string | null
  is_paused: boolean
  position_ticks?: number | null
  duration_ticks?: number | null
  progress: number
  started_at?: string | null
  updated_at?: string | null
}

export const embyApi = {
  // 账号卡（服务器地址 / Emby 用户名 / 播放器一键导入 scheme，scheme 不含密码）
  getAccountCard: () => {
    // PA-054：把手里那把图片 key 经请求头带回去，够新后端就复用不轮换；
    // 多处视图反复读卡不再互相踢掉对方的 key。没 key 时不带头，走轮换老路。
    const currentKey = getEmbyApiKey()
    return api.get<never, AccountCard>(
      '/api/user/emby/server',
      currentKey ? { headers: { 'X-Web-Image-Key': currentKey } } : undefined,
    ).then((card) => {
      if (card?.emby_api_key) setEmbyApiKey(card.emby_api_key)
      return card
    })
  },

  // 续看列表（首页「继续观看」：单集按剧聚合，带上次播放的客户端 / 设备）
  // config 只作单请求覆盖（如首页分级超时）；不传时走全局默认，不改全局口径
  getResume: (limit = 12, config?: AxiosRequestConfig) =>
    api.get<never, { items: PortalResumeItem[] }>('/api/user/emby/resume', { ...config, params: { limit } }),

  // 首页分区（媒体库学习 L6：注册表驱动；开关关时 404，调用方回落旧布局）
  getHomeSections: (config?: AxiosRequestConfig) =>
    api.get<never, { sections: HomeSection[] }>('/api/user/media-library/home/sections', config),

  // 媒体库设置（学习规格：默认主题 + 每主题集合显隐/排序，按用户存取；
  // PUT 回最新完整结果，页面以回包为准回填）
  getLibrarySettings: () => api.get<never, LibrarySettings>('/api/user/media-library/settings'),
  updateLibrarySettings: (payload: LibrarySettingsUpdate) =>
    api.put<never, LibrarySettings>('/api/user/media-library/settings', payload),

  // 继续观看藏 / 取消藏 / 已藏清单（媒体库学习 L9：剧集卡传单集 guid）
  hideResumeItem: (itemGuid: string) => api.post<never, { ok: boolean }>(`/api/user/media-library/resume/${itemGuid}/hide`),
  unhideResumeItem: (itemGuid: string) => api.post<never, { ok: boolean }>(`/api/user/media-library/resume/${itemGuid}/unhide`),
  getHiddenResume: () => api.get<never, { items: HiddenResumeItem[] }>('/api/user/media-library/resume/hidden'),

  // 下一集藏 / 取消藏 / 已藏清单（审计 ❌1：按剧关闭，传被关那集 guid；
  // 下一集变了关闭自动失效，已藏清单只列仍生效的）
  hideNextUpItem: (episodeGuid: string) => api.post<never, { ok: boolean }>(`/api/user/media-library/next-up/${episodeGuid}/hide`),
  unhideNextUpItem: (episodeGuid: string) => api.post<never, { ok: boolean }>(`/api/user/media-library/next-up/${episodeGuid}/unhide`),
  getHiddenNextUp: () => api.get<never, { items: HiddenNextUpItem[] }>('/api/user/media-library/next-up/hidden'),

  // 片库热搜榜（近 7 天搜索词聚合；无数据时 items 为空，搜索页整行不渲染）
  getHotSearchTerms: (limit = 10) =>
    api.get<never, { items: HotSearchTerm[] }>('/api/user/media-library/search/hot', { params: { limit } }),

  // 收藏列表
  getFavorites: () => api.get<never, { items: PortalMediaItem[] }>('/api/user/emby/favorites'),

  // 收藏/取消收藏
  toggleFavorite: (itemId: string) => api.post<never, { is_favorite: boolean }>(`/api/user/emby/favorites/${itemId}`),

  // 演职人员收藏（人员键：tmdb:<id> 优先，无 TMDB id 时 name:<归一化姓名>）
  getPersonFavorites: () => api.get<never, { items: PortalPerson[] }>('/api/user/emby/people/favorites'),

  // 收藏/取消收藏某位演职人员（传任意形式的人员键，后端解析/升级为规范键）
  togglePersonFavorite: (key: string) =>
    api.post<never, { success: boolean; is_favorite: boolean; key: string }>('/api/user/emby/people/favorites', { key }),

  // 人员详情（基本信息 + 参演作品 + 当前用户收藏状态）
  getPersonDetail: (key: string) => api.get<never, PortalPersonDetail>('/api/user/emby/people/detail', { params: { key } }),

  // 观看统计
  getStats: () => api.get<never, WatchStats>('/api/user/emby/stats'),

  // 观看历史（按条目去重，含设备 / 客户端）
  getHistory: (params?: { limit?: number; offset?: number; item_type?: string }) =>
    api.get<never, WatchHistory>('/api/user/emby/history', { params }),
}

// ==================== 站内消息 API（backend/api/user.py + admin 联动） ====================

export interface StationMessage {
  id: number
  title: string
  content: string
  message_type: string
  related_id?: number | null
  is_read: boolean
  created_at: string
  from_user?: string | null
}

export const messageApi = {
  getMessages: (params?: { unread_only?: boolean; limit?: number }) =>
    api.get<never, StationMessage[]>('/api/user/messages', { params }),

  getUnreadCount: () => api.get<never, { unread_count: number }>('/api/user/messages/unread-count'),

  markAsRead: (messageId: number) => api.post(`/api/user/messages/${messageId}/read`),

  markAllRead: () => api.post('/api/user/messages/read-all'),
}

// ==================== 公告 API ====================

export interface Announcement {
  id: number
  title: string
  content: string
  type: string
  is_pinned: boolean
  created_at: string
}

export const announcementApi = {
  getAnnouncements: () => api.get<never, Announcement[]>('/api/user/announcements'),
}

// ==================== 工单 API ====================

export interface Ticket {
  id: number
  title: string
  category: string
  status: string
  priority: string
  created_at: string
  updated_at: string
}

export interface TicketMessage {
  id: number
  message: string
  is_admin: boolean
  created_at: string
  admin_name?: string | null
}

// ==================== 插件状态（G4 落点：GET /api/site/plugins） ====================

export interface PluginStateEntry {
  enabled: boolean
  status: string
}

let pluginStatesCache: Promise<Record<string, PluginStateEntry>> | null = null

/** 插件启停状态（全站只拉一次，入口显隐判定用）：形状
 * {plugins: {id: {enabled, status}}}；读取失败回落空表——缺失的
 * 插件按内置默认（启用）处理，绝不因状态接口故障误藏入口。 */
export function fetchPluginStates(): Promise<Record<string, PluginStateEntry>> {
  if (!pluginStatesCache) {
    pluginStatesCache = api
      .get<never, { plugins: Record<string, PluginStateEntry> }>('/api/site/plugins')
      .then((r) => r?.plugins || {})
      .catch(() => ({}))
  }
  return pluginStatesCache
}

export function pluginEnabled(
  states: Record<string, PluginStateEntry>,
  id: string,
): boolean {
  const s = states[id]
  return s ? s.enabled : true
}

/** 工单（插件化批 1：内置插件 aetrix.tickets，接口经插件分发；
 * 列表类载荷由分发层统一包 {"data": [...]} 信封，这里解包回数组） */
export const ticketApi = {
  getMyTickets: (params?: { status_filter?: string }) =>
    api
      .get<never, { data: Ticket[] }>('/api/plugins/aetrix.tickets/tickets', { params })
      .then((r) => (Array.isArray(r) ? r : r.data) as Ticket[]),

  create: (data: { title: string; category?: string; message: string }) =>
    api.post<never, { success: boolean; ticket_id: number; message: string }>('/api/plugins/aetrix.tickets/tickets', data),

  getMessages: (ticketId: number) =>
    api
      .get<never, { data: TicketMessage[] }>(`/api/plugins/aetrix.tickets/tickets/${ticketId}/messages`)
      .then((r) => (Array.isArray(r) ? r : r.data) as TicketMessage[]),

  reply: (ticketId: number, message: string) =>
    api.post(`/api/plugins/aetrix.tickets/tickets/${ticketId}/messages`, { message }),

  close: (ticketId: number) => api.post(`/api/plugins/aetrix.tickets/tickets/${ticketId}/close`),
}

// ==================== 求片 API ====================

export interface MediaSeekRequest {
  id: number
  movie_name: string
  year?: string | null
  type?: string | null
  note?: string | null
  status: string
  admin_note?: string | null
  /** 剧集按整季申请："1,2" 或 "all"（全季）；电影为空 */
  season?: string | null
  /** 季的展示文案（后端统一生成：全季 / 第 1、2 季） */
  season_label?: string
  /** TMDB 条目 id（从候选列表带过来；手填片名为空） */
  tmdb_id?: string | null
  /** 作品海报（提交快照或库内条目海报，后端统一回退；都没有为空） */
  poster_url?: string | null
  /** 原名投下的兜底行（没绑 TMDB 候选、待人工确认）；选片行为 false */
  title_only?: boolean
  /** 求片分类：seek 整片求片 / missing_episodes 补缺集求片 */
  request_kind?: string
  /** 补缺集行的大白话缺集文案（后端统一生成；整片求片为空） */
  missing_text?: string
  /** 已入库的条目 guid：completed 时可直接跳详情观看 */
  emby_item_id?: string | null
  /** 这部片求给哪个服（多服运营时由用户选择 / 单服自动带出） */
  realm_id?: number | null
  realm_name?: string
  created_at: string
  /** v2 附议数 */
  vote_count?: number
  /** Step 1 加权附议和（投票时刻等级权重快照之和） */
  weighted_vote_count?: number
  /** v2 当前用户是否已附议 */
  voted?: boolean
}

/** TMDB 搜索候选（求片表单用）：in_library=true 的已在库，直接看不用求 */
export interface MediaSeekCandidate {
  tmdb_id: string
  /** movie / series（剧集要选季） */
  kind: 'movie' | 'series'
  name: string
  /** 原名（TMDB 原名；与中文名相同或缺失时为空串） */
  original_name?: string
  year: string
  overview?: string
  poster_url?: string | null
  rating?: number | null
  in_library: boolean
  /** 在库时对应条目 guid（可直接跳详情） */
  library_item_id?: string | null
  /** 已有未完成的求片（任何人）——求片态动作分化用 */
  open_seek?: boolean
  /** 已有未完成的追新（任何人，含补缺集）——追新态动作分化用 */
  open_chase?: boolean
}

/** 剧集的一季（TMDB） */
export interface TvSeason {
  season_number: number
  name: string
  episode_count: number
  air_date?: string
}

export interface MediaSeekQuota {
  used_today: number
  daily_limit: number
  remaining: number
}

/** 库存检查命中项（在自建媒体库中已存在） */
export interface MediaLookupItem {
  id: string
  /** 数字主键：追剧订阅口只认它，供选剧订阅取用 */
  item_id?: number
  name: string
  type: string
  year?: string | number | null
  poster_url?: string | null
}

export const mediaSeekApi = {
  getMyRequests: (params?: { status_filter?: string }) =>
    api.get<never, { requests: MediaSeekRequest[]; quota: MediaSeekQuota }>('/api/user/media-seek', { params }),

  /** 求片前库存检查：片名是否已在库中（TMDB 未配置时的回退路径） */
  lookup: (name: string) =>
    api.get<never, { in_library: boolean; items: MediaLookupItem[] }>('/api/user/media-seek/lookup', {
      params: { name },
    }),

  /** TMDB 候选搜索：列条目并标出哪些已在库（configured=false 时前端回退本地查库） */
  search: (query: string, type?: string) =>
    api.get<never, { configured: boolean; degraded: boolean; results: MediaSeekCandidate[] }>('/api/user/media-seek/search', {
      params: { query, ...(type ? { type } : {}) },
    }),

  /** 剧集的季列表（按整季申请时的季选择器） */
  seasons: (tmdbId: string) =>
    api.get<never, { seasons: TvSeason[] }>('/api/user/media-seek/seasons', {
      params: { tmdb_id: tmdbId },
    }),

  create: (data: {
    movie_name: string
    year?: string
    type?: string
    note?: string
    /** 求给哪个服；多个服都买了会员时需要用户选一个 */
    realm_id?: number
    /** 从 TMDB 候选带过来的 id（管理端靠它匹配「真的入库了吗」） */
    tmdb_id?: string
    /** 剧集按整季申请："1,2" 或 "all"（全季） */
    season?: string
    /** TMDB 候选海报地址快照（按作品组织展示用） */
    poster_url?: string
  }) =>
    api.post<never, {
      success: boolean
      request_id: number
      message: string
      /** 选片投愿查重：created=false 表示没建新行（同 tmdb 已有心愿） */
      created?: boolean
      /** created=false 时：本次是否已转为附议、那行当前附议数 */
      voted?: boolean
      vote_count?: number
      /** 本次落行是否为原名投下的兜底行（待人工确认） */
      title_only?: boolean
    }>('/api/user/media-seek', data),

  /** 撤回尚未处理的求片 */
  withdraw: (requestId: number) => api.delete(`/api/user/media-seek/${requestId}`),

  /** 追新：从库内作品行发起（绑定 tmdb；他人已有未完成追新时转附议） */
  createChase: (data: {
    tmdb_id: string
    note: string
    type?: string
    poster_url?: string
  }) =>
    api.post<never, {
      success: boolean
      request_id: number
      message: string
      created?: boolean
      voted?: boolean
      vote_count?: number
    }>('/api/user/media-seek/chase', data),

  /** 作品请求详情：按作品汇集全部公开请求（tmdb 优先，无 tmdb 按片名认亲） */
  work: (params: { tmdb_id?: string; name?: string; year?: string; type?: string }) =>
    api.get<never, WorkDetail>('/api/user/media-seek/work', { params }),

  /** 给自己的未完结请求追加补充说明 */
  supplement: (requestId: number, body: string) =>
    api.post<never, { success: boolean; supplement: WorkSupplement }>(
      `/api/user/media-seek/${requestId}/supplement`,
      { body },
    ),

  /** v2 附议 / 取消附议（每人每条只能附议一次，不能给自己附议） */
  vote: (requestId: number) =>
    api.post<never, { success: boolean; voted: boolean; vote_count: number; weighted_vote_count: number }>(
      `/api/user/media-seek/${requestId}/vote`,
    ),

  /** v2 热门求片：所有人 pending 的求片（匿名），按附议数排序 */
  hot: () =>
    api.get<never, { requests: HotMediaSeekRequest[] }>('/api/user/media-seek/hot'),

  /** 请求广场：全站求片按媒体身份聚合（一部片一张卡，后端真聚合）。
   *  status 用统一状态名（pending/doing/done/rejected），kind 用 seek/chase，
   *  q 按片名搜话题；反馈工单不进广场，故 feedback_count 恒为 0（后端数据口径）。 */
  plaza: (params?: { status?: string; kind?: string; q?: string }) =>
    api.get<never, { groups: PlazaGroup[] }>('/api/user/media-seek/plaza', { params }),

  /** 候选卡缺集信息（只读）：在库剧缺哪几集、求补到哪一步 */
  missing: (tmdbId: string) =>
    api.get<never, MissingInfo>('/api/user/media-seek/missing', {
      params: { tmdb_id: tmdbId },
    }),

  /** 一键求补这些集：落补缺集求片；已有别人在求时转成附议 */
  requestMissing: (tmdbId: string, realmId?: number) =>
    api.post<never, {
      success: boolean
      request_id: number
      message: string
      created?: boolean
      voted?: boolean
      vote_count?: number
    }>('/api/user/media-seek/missing-request', {
      tmdb_id: tmdbId,
      ...(realmId ? { realm_id: realmId } : {}),
    }),
}

/** 候选卡缺集信息（后端 GET /api/user/media-seek/missing） */
export interface MissingInfo {
  in_library: boolean
  series_item_id: number | null
  series_name: string
  has_missing: boolean
  missing_count: number
  /** {季号: [缺的集号]} */
  missing_detail: Record<string, number[]>
  /** 大白话文案，如「第 1 季缺第 2、5 集」 */
  missing_text: string
  /** 该剧未完结的补缺集求片（没有为 null） */
  request: {
    id: number
    vote_count: number
    voted: boolean
    mine: boolean
    status: string
  } | null
}

/** v2 热门求片行（匿名展示） */
export interface HotMediaSeekRequest {
  id: number
  movie_name: string
  year?: string | null
  type?: string | null
  /** 原名投下的兜底行（没绑 TMDB 候选、待人工确认） */
  title_only?: boolean
  /** 求片分类：seek 整片求片 / missing_episodes 补缺集求片 */
  request_kind?: string
  /** 补缺集行的大白话缺集文案（整片求片为空） */
  missing_text?: string
  season_label?: string
  vote_count: number
  /** Step 1 加权附议和（投票时刻等级权重快照之和） */
  weighted_vote_count: number
  voted: boolean
  mine: boolean
  created_at: string
}

/** 补充说明一条（作品详情里挂在请求卡下） */
export interface WorkSupplement {
  id: number
  body: string
  mine: boolean
  created_at: string
}

/** 作品请求详情里的一条请求（后端 GET /api/user/media-seek/work） */
export interface WorkRequestRow {
  id: number
  /** 展示分类：seek 求片 / chase 追新（补缺集也归 chase） */
  kind: 'seek' | 'chase'
  request_kind: string
  status: string
  /** 统一状态名：pending/doing/done/rejected */
  state: 'pending' | 'doing' | 'done' | 'rejected'
  movie_name: string
  note?: string | null
  season_label?: string
  missing_text?: string
  admin_note?: string | null
  vote_count: number
  voted: boolean
  mine: boolean
  created_at: string
  supplements: WorkSupplement[]
}

/** 作品请求详情（按作品汇集：作品头＋全部请求＋我的未完结指针） */
export interface WorkDetail {
  work: {
    tmdb_id?: string | null
    name: string
    year?: string | null
    type?: string | null
    poster_url?: string | null
    in_library: boolean
    library_item_id?: string | null
  }
  counts: { seek: number; chase: number; feedback: number; total: number }
  /** 我未完结的请求 id（同类型拦截提示读它） */
  my_open: { seek: number | null; chase: number | null }
  requests: WorkRequestRow[]
}

/** 请求广场的一张媒体聚合卡（后端 GET /api/user/media-seek/plaza 的 groups 项） */
export interface PlazaGroup {
  /** 媒体身份键：tmdb:{id} 或 title:{归一化片名}|{年份}|{类型} */
  key: string
  tmdb_id?: string | null
  movie_name: string
  year?: string | null
  /** movie / series */
  type?: string | null
  /** 库内海报（命中库内条目才有；外链或 EA Images 路由，渲染走 imageAuthUrl） */
  poster_url?: string | null
  /** 库内已有这部片（完成行 / 条目命中任一成立） */
  in_library: boolean
  /** 库内条目 id（「去看这部」跳转用；没有为 null） */
  emby_item_id?: string | null
  /** 处理中（pending+approved）条数 */
  processing_count: number
  seek_count: number
  /** 追新＝补缺集行数（本站的追新形态） */
  chase_count: number
  /** 工单不进广场：恒为 0（后端数据口径，不是估算） */
  feedback_count: number
  total_count: number
  latest_at: string
  /** 可附议的 pending 明细行（形态同 HotMediaSeekRequest，最多 10 条） */
  requests: HotMediaSeekRequest[]
}

// ==================== 订阅 API（backend/api/user.py，管理员在后台授予） ====================

export interface MySubscription {
  id: number
  plan_name: string
  /** 会员属于哪个服（一个服一个，多服会员分开看） */
  realm_id?: number | null
  realm_name?: string
  start_date: string
  end_date: string
  status: string
  auto_renew: boolean
  days_left: number
}

/** 订阅记录一行：订单行用下单时的 item_name 快照；发放行（兑换/授予）金额为 null */
export interface SubscriptionRecordRow {
  kind: 'order' | 'grant'
  time: string | null
  name: string
  days: number | null
  amount: number | null
  /** order: pending/paid/refunded/closed；grant: active/expired/cancelled */
  status: string
  /** 到期时间：订单行取其履约订阅的结束时间，未履约/无订阅为 null */
  expires_at: string | null
}

/**
 * 临期阈值（天）：与后台「到期前提醒」同一口径（backend/reminders.py 默认 7/3/1）。
 * 用户端不自己写 7：改了后端档位后，界面上的提醒也该跟着换。
 */
export const EXPIRY_WARN_DAYS = 7

/** 是否即将到期（没有订阅或已过期都不算） */
export function isExpiringSoon(sub: MySubscription | null | undefined): boolean {
  return !!sub && sub.status === 'active' && sub.days_left > 0 && sub.days_left <= EXPIRY_WARN_DAYS
}

export const subscriptionApi = {
  // 我的订阅列表（含剩余天数）
  getMine: () => api.get<never, MySubscription[]>('/api/user/subscriptions'),
  // 我的订阅记录（购买订单＋无订单发放的合并时间线）
  getRecords: () => api.get<never, { records: SubscriptionRecordRow[] }>('/api/user/subscriptions/records'),
  // 终止订阅（立即失效）
  cancel: (id: number) => api.post<never, { success: boolean; message: string }>(`/api/user/subscriptions/${id}/cancel`),
  // 自动续订开关：到期前 24 小时自动续订，余额不足则不续
  setAutoRenew: (id: number, enabled: boolean) => api.post<never, { success: boolean; auto_renew: boolean; message: string }>(`/api/user/subscriptions/${id}/auto-renew`, { enabled }),
}

// ==================== 想看商店求片 R1 读口（backend/api/store_requests.py） ====================
// 总闸 STORE_ENABLED 关时读口都 404（与商店同款惰性 404），调用方按“商店未开启”处理。
// 读口要登录 + 有效会员订阅（非会员 403）。登记写口已下线（后端 410）：
// 求片登记合并到许愿池（mediaSeekApi 建单/投票），这里只剩我的列表与榜单两个读口。

/** 求片展示态（与后端 R1_STATE_LABELS 同口径；未知态原样回，前端不编造） */
export type StoreRequestState =
  | 'registered'
  | 'seeking'
  | 'stored'
  | 'not_found'
  | 'withdrawn'
  | 'in_library'

/** 一条求片记录（我的列表 / 榜单同形；request_id 为 null 只出现在“已在库”这一支） */
export interface StoreRequestRecord {
  request_id: number | null
  tmdb_id: string
  movie_name?: string | null
  vote_count: number
  /** Step 1 加权附议和（投票时刻等级权重快照之和） */
  weighted_vote_count: number
  status: string
  state: StoreRequestState
  in_library: boolean
  library_item_id?: number | null
  voted: boolean
  message: string
}

export interface StoreRequestListResponse {
  items: StoreRequestRecord[]
}

export const storeRequestsApi = {
  // 我的求片：创建的 + 附议过的（tmdb 绑定行）
  getMine: () => api.get<never, StoreRequestListResponse>('/api/user/store/requests'),

  // 求片榜：处理中的行按附议数排榜
  getBoard: () => api.get<never, StoreRequestListResponse>('/api/user/store/requests/board'),
}

