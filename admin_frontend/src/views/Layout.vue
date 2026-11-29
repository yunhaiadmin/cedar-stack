<script setup lang="ts">
/**
 * 管理后台外壳（Console v6）
 *
 * 结构：固定侧边栏（≤1024px 变抽屉）+ 顶栏（页面标题 / 刷新 / 管理员菜单）+ 内容区。
 * 手机上抽屉打开时锁背景滚动、Esc / 点遮罩 / 切路由都能关。
 *
 * v2.54（ax 口径，批 1 重设计）：外壳与用户端 AxTopBar 同一套语言——玻璃侧边栏 /
 * 玻璃顶栏 + 顶部淡彩光晕、无衬线品牌字、彩虹品牌标、三枚同配方的圆形图标按钮。
 * 侧边栏不再是「可折叠手风琴」：分区标题是常驻的小眉题，每一项带自己的图标，
 * 当前页 = 玻璃胶囊 + 左侧一颗彩虹指示点。分区按重新布局为 7 组（概览 / 用户 /
 * 安全与准入 / 经营 / 内容 / 媒体 / 系统），所有路径与权限标记一个没少。
 *
 * v2.55：桌面侧边栏可折叠成 68px 图标条（顶栏按钮切换、localStorage 记住状态、
 * 折叠时文字靠 title 悬停提示；≤1024px 抽屉形态一字未动）。
 *
 * 改版批 0+1（2026-11-29）：侧栏默认只显示常驻项（16 项），其余 29 项收进
 * 每组底部的「展开全部」入口（点开露出本组其余全部、可再收起）；页面与路由
 * 一个不删，命令面板照常能搜到全部页面。当前路由落在收起项上时该组自动展开
 * 并高亮当前项；展开状态记 localStorage。顶栏快捷入口不在此批范围，不动。
 *
 * v2.25.0：一级导航按**交付链**重组（仪表盘 / 用户与账号 / 媒体与交付 / 求片与内容 /
 * 运营中心 / 服务支持 / 系统与审计）——“多服”不再是要先理解的一级概念：
 * 服与线路的归属关系在「服务器」页按范围看，顶栏那个切换器只管当前作用域。
 * 所有页面路径一个字没动（旧收藏、外部链接照旧打开），改的只是分组与名称。
 */
import { computed, nextTick, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { formatServerTime } from '@/utils/serverTime'
import { RouterView, RouterLink, useRoute, useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { toAdminError } from '@/utils/errorMessage'
import {
  LayoutDashboard, Users, Package, Ticket, Settings, Server,
  Menu, X, ChevronDown, ChevronUp, RefreshCw, LogOut, KeyRound, ExternalLink,
  CheckCircle2, Route as RealmIcon, Lock, Search, Wallet, Crown, MessageSquareDashed, Link2,
  TriangleAlert, ScrollText, Smartphone, MonitorCog, MonitorOff, ShieldAlert, Ban, Library, Eye,
  Image as ImageIcon,
  Database, Megaphone, Receipt, TicketPercent, UserPlus, KeySquare,
  UserCog, Activity, HandCoins,
  Sun, Moon, MonitorSmartphone, ListChecks, Flag, Gauge, Heart, Clapperboard, Flame, Captions,
  PanelLeftClose, PanelLeftOpen, MonitorPlay, Copy, Puzzle } from 'lucide-vue-next'
import {
  changePassword,
  disableMagicLink,
  fetchMagicLinkStatus,
  fetchPluginStates,
  generateMagicLink,
  type MagicLinkStatus,
} from '@/api/admin'
import { useAuthStore } from '@/stores/auth'
import { useRealmStore } from '@/stores/realm'
import { useBreakpoint } from '@/composables/useBreakpoint'
import { useFocusTrap } from '@/composables/useFocusTrap'
import CommandPalette, { type PaletteItem } from '@/components/CommandPalette.vue'
import BrandMark from '@/components/BrandMark.vue'
// v2.42.4：后台白日/黑暗双主题（与用户端同一套三档口径）
import { useAdminTheme } from '@/composables/useTheme'
// 站名 / Logo 来自「站点与品牌」能力（改完刷新即生效，不用重新构建）
import { APP_VERSION as APP_VERSION_BASE, branding, siteName } from '@/composables/branding'

const route = useRoute()
const router = useRouter()
const auth = useAuthStore()
const realm = useRealmStore()
const { isTablet } = useBreakpoint()
// 外观三档：跟随系统 / 白日 / 黑暗。composable 自带 onMounted 挂监听，
// 切换只改 html[data-theme]，浅色令牌全在 tokens.css 的浅色块里
const { preference: themePreference, setPreference: setThemePreference } = useAdminTheme()

interface ThemeOption {
  value: 'system' | 'light' | 'dark'
  label: string
  title: string
}

const themeOptions: ThemeOption[] = [
  { value: 'system', label: '自动', title: '跟随系统' },
  { value: 'light', label: '白日', title: '白日模式' },
  { value: 'dark', label: '黑暗', title: '黑暗模式' },
]

/** 顶栏外观按钮（v2.42.9）：侧栏 foot 那排三段切换器**已删**，外观在本端只剩这一枚按钮，
 * 点一下轮换一档：跟随系统 → 白日 → 黑暗。
 *
 * 「自动」必须进这个环：旧版按钮只在白日/黑暗之间来回、「自动」档得去侧栏选，
 * 侧栏那排删掉后就再也回不到跟随系统了——这是本轮唯一的功能性取舍，在这里备查。 */
function cycleTheme() {
  const idx = themeOptions.findIndex((o) => o.value === themePreference.value)
  setThemePreference(themeOptions[(idx + 1) % themeOptions.length].value)
}

/** 当前档 / 下一档：按钮只有图标，说明全在 title / aria-label 里 */
const themeCurrent = computed(
  () => themeOptions.find((o) => o.value === themePreference.value) || themeOptions[0],
)
const themeNext = computed(
  () => themeOptions[(themeOptions.indexOf(themeCurrent.value) + 1) % themeOptions.length],
)
const themeTitle = computed(() => `外观：${themeCurrent.value.label}（点击切到${themeNext.value.label}）`)

/** 当前账号是不是超级管理员（角色见 backend/admin_roles.py）：只影响导航上的标记 */
const isSuper = computed(() => auth.admin?.is_super !== false)
/** 为什么有些入口标着锁：不是 super 时那些页面只能看、不能改 */
const SUPER_ONLY_HINT = '需要超级管理员角色：可以查看，保存会被服务端拒绝'
/** 侧边栏里的角色名（来自后端 /auth/me）：以前写死「超级管理员」，有角色后就不再真实了 */
const roleLabel = computed(() => auth.admin?.role_label || '超级管理员')

const APP_VERSION = APP_VERSION_BASE

const drawerOpen = ref(false)

// ==================== 桌面侧边栏折叠（v2.55，用户 2026-11-06 点名） ====================

/** 折叠状态存 localStorage：刷新 / 下次打开保持上次选择；读不到（隐私模式等）就默认展开 */
const NAV_COLLAPSED_KEY = 'aetrix.admin.nav_collapsed'
const navCollapsed = ref(false)
try {
  navCollapsed.value = localStorage.getItem(NAV_COLLAPSED_KEY) === '1'
} catch {
  /* 存取不可用时不拦使用，本次会话内仍可折叠 */
}

function toggleNavCollapsed() {
  navCollapsed.value = !navCollapsed.value
  try {
    localStorage.setItem(NAV_COLLAPSED_KEY, navCollapsed.value ? '1' : '0')
  } catch {
    /* 写不进去不影响本次切换 */
  }
}

/** 移动端抽屉模式下的 focus trap：窄屏侧边栏是覆盖层抽屉，Tab 不能跑到背后去 */
const sidebarRef = ref<HTMLElement | null>(null)
const sidebarTrapActive = computed(() => drawerOpen.value && isTablet.value)
useFocusTrap(sidebarRef, sidebarTrapActive)

interface NavItem {
  path: string
  label: string
  /** 侧边栏 / 命令面板里这一项的图标 */
  icon: unknown
  /** 仅超级管理员可写（v2.26.0）：其他角色能看，改不了——入口上直接标出来 */
  superOnly?: boolean
}

interface NavGroup {
  title: string
  icon: unknown
  items: NavItem[]
}

/**
 * 导航分区（2026-10-25 重新布局批 1）：7 组——概览 / 用户 / 安全与准入 / 经营 /
 * 内容 / 媒体 / 系统。观测类只读内容不再占导航（见各页内标签），开关跟功能走。
 * 路径、权限标记一个字没动（旧收藏、外部链接照旧打开）。
 */
const navGroups: NavGroup[] = [
  { title: '概览', icon: LayoutDashboard, items: [{ path: '/', label: '仪表盘', icon: LayoutDashboard }] },
  {
    title: '用户',
    icon: Users,
    items: [
      { path: '/users', label: '用户', icon: Users },
      // 用户收藏查看（二期缺口项 6）：按用户只读查看收藏
      { path: '/user-favorites', label: '用户收藏', icon: Heart },
      { path: '/subscriptions', label: '订阅与权益', icon: Crown },
      { path: '/devices', label: '设备与安全', icon: Smartphone },
      { path: '/login-logs', label: '登录日志', icon: ScrollText },
      // 管理员与权限是「人」的操作，从系统组移入用户组
      { path: '/admins', label: '管理员与权限', icon: UserCog, superOnly: true },
    ],
  },
  {
    // 「谁能进、能做什么」三件事：它们都是全站级开关，影响所有人
    title: '安全与准入',
    icon: ShieldAlert,
    items: [
      // 客户端能做什么（转码 / 清晰度 / 准入 / 下载与设备）：与「设备与安全」互为补充
      { path: '/client-policy', label: '客户端策略', icon: MonitorCog, superOnly: true },
      // 防共享：跨城市轨迹 + 同播检测。默认关闭，但「处置」档会停用账号 → 仅超管可改
      { path: '/share-guard', label: '防共享', icon: ShieldAlert, superOnly: true },
      // 访问拦截：UA 关键词 + IP 归属地。默认全关，但一旦打开就直接影响所有人能否访问 → 仅超管可改
      { path: '/access-guard', label: '访问拦截', icon: Ban, superOnly: true },
      // 播放器登录黑名单：命中的播放器在客户端登录环节被拒。后端未收超管名单，运营可改，故不标 superOnly
      { path: '/player-blacklist', label: '播放器黑名单', icon: MonitorOff },
      { path: '/plugins', label: '插件管理', icon: Puzzle },
    ],
  },
  {
    title: '经营',
    icon: Package,
    items: [
      { path: '/goods', label: '订阅套餐', icon: Package },
      { path: '/orders', label: '订单', icon: Receipt },
      { path: '/coupons', label: '优惠券', icon: TicketPercent },
      { path: '/invitations', label: '邀请管理', icon: UserPlus },
      { path: '/agents', label: '代理分销', icon: HandCoins },
      // 团队管理（2026-11-18 重建批 3）：购买制团队列表＋开通＋配置
      { path: '/teams', label: '团队管理', icon: Users },
      { path: '/wallet', label: '钱包管理', icon: Wallet },
      { path: '/codes', label: '码管理', icon: KeySquare },
    ],
  },
  {
    // 求片 / 公告 / 工单都是「和用户对话」
    title: '内容',
    icon: MessageSquareDashed,
    items: [
      { path: '/media-seek', label: '求片管理', icon: MessageSquareDashed },
      // 一起看管理（二期缺口）：活房间观测 + 强制关房（写审计）
      { path: '/watch-together', label: '一起看管理', icon: MonitorPlay },
      // 追剧订阅管理（二期缺口项 2）：全站订阅列表＋管理员代取消
      { path: '/series-follows', label: '追剧订阅', icon: Clapperboard },
      // 热搜管理（二期缺口「搜索排序/热搜管理」）：热搜榜置顶/下榜/删词
      { path: '/search-hot', label: '热搜管理', icon: Flame },
      // 弹幕治理（内容治理面）：弹幕列表/删除＋用户禁言（发送口真查）
      { path: '/danmaku-admin', label: '弹幕治理', icon: Ban },
      { path: '/announcements', label: '公告管理', icon: Megaphone },
      // 官网内容（二期缺口）：落地页整页文案编辑（首屏/合作方/卖点），存 landing_content
      { path: '/landing-content', label: '官网内容', icon: MonitorSmartphone },
      { path: '/tickets', label: '工单', icon: Ticket },
      // 等级治理：举报终审队列 + 治理停权（复核达标的举报在这里受理 / 驳回）
      { path: '/governance', label: '举报与停权', icon: Flag },
    ],
  },
  {
    // 交付链：谁在出流 → 内容从哪来 → 内容怎么组织（旧页里的 服管理 不再占一个一级入口）
    title: '媒体',
    icon: Server,
    items: [
      { path: '/servers', label: '服务器', icon: Server },
      // 线路管理（2026-11-19）：播放线路的配额/用量按大类（线路分类）分组一页管完（服管理旁、同组）
      { path: '/lines', label: '线路管理', icon: Gauge },
      { path: '/emby', label: '媒体库', icon: Library },
      // 谁能看到哪些库（服务器默认范围 + 指定用户覆盖）：默认关闭，不改现有行为
      { path: '/library-scope', label: '可见范围', icon: Eye },
      // 条目级的元数据（重刮 / 绑定 TMDB / 补全进度）与「按库配置」分开一处
      { path: '/metadata-sources', label: '元数据来源', icon: Database },
      // 识别审查：自动刮削认不准（有候选没过置信线）的条目带证据排队，人工在这里处置
      { path: '/identify-review', label: '识别审查', icon: ListChecks },
      // 人物条目管理：同一个人被刮成两份时在这里改名 / 合并（源人物关联改指目标）
      { path: '/people', label: '人物管理', icon: Users },
      // 缺集清单：哪部剧缺哪几集、缺了多久、几个人在求补
      { path: '/missing-episodes', label: '缺集清单', icon: ListChecks },
      // 字幕管理（二期全缺第 7 项）：已入库字幕轨（内嵌＋外挂）的只读盘点
      { path: '/subtitles', label: '字幕管理', icon: Captions },
      // 贡献池：用户贡献盘组成的公共缓存池，成员生命周期管理（goal-33 PR-4）
      // 转存变体（O-02 补缺）：转存副本登记/任务观测＋条目级手动转存与解绑
      { path: '/transfer-variants', label: '转存变体', icon: Copy },
      // 重新布局批 5：115/GDrive 账号降为「服务器」页「存储账号」标签，导航不再单列（旧路由跳到对应子标签）
    ],
  },
  {
    title: '系统',
    icon: Settings,
    items: [
      { path: '/settings', label: '系统设置', icon: Settings, superOnly: true },
      // 操作日志：页内含「双盘审计」标签（双盘留痕台账已并入本页，旧 /admin/audit 跳到该标签）
      { path: '/logs', label: '操作日志', icon: ScrollText },
      // Batch E（健康体系合并）：「服务健康」＋「健康总览」合并为一页「系统健康」，导航只留一个入口
      { path: '/health', label: '系统健康', icon: Activity },
      // 4K 探针结果（二期缺口）：真机探针回传记录只读查看
      { path: '/probe-4k', label: '4K 探针结果', icon: Gauge },
      // v2.56.0：任务总览——所有后台任务一页看完（状态/进度/开关）
      { path: '/tasks', label: '任务总览', icon: ListChecks },
      { path: '/api-keys', label: 'API Key', icon: KeyRound, superOnly: true },
    ],
  },
]

/**
 * 不占导航位置、但仍要归属到某个分组的页面（只负责面包屑归属与分组展开）：
 * - 服管理 = 媒体里的一条支线。放进导航就会让「多服」又变成要先理解的一级概念——
 *   它的入口在「服务器」页里。
 * - 图片与顺序 = 媒体里的支线。页保留、导航不占位，入口只剩直接地址与命令面板。
 */
const OFF_NAV_GROUP: Record<string, string> = { '/realms': '媒体', '/media-library': '媒体' }

/** 某个路径归哪个分组（含不占导航位置的页面，见 OFF_NAV_GROUP） */
function groupOf(path: string): NavGroup | undefined {
  const group = navGroups.find((g) => g.items.some((i) => i.path === path))
  if (group) return group
  const title = OFF_NAV_GROUP[path]
  return title ? navGroups.find((g) => g.title === title) : undefined
}

/** 当前路由所在分组 */
const activeGroup = computed(() => groupOf(canonicalPath.value))

// ==================== 侧栏常驻 + 组内展开（改版批 0+1，2026-11-29 用户亲点） ====================

/** 常驻项：默认显示在侧栏的 16 项；其余 29 项收进组底「展开全部」。
 * 用户亲点的常驻 15 项 + 「设备与安全」（两边都没列出，放常驻），
 * 16 常驻 + 29 展开 = 45 项，页面与路由一个不少。 */
const RESIDENT_PATHS = new Set([
  '/', '/users', '/subscriptions', '/devices', '/orders', '/goods',
  '/wallet', '/invitations', '/agents', '/teams', '/tickets',
  '/media-seek', '/emby', '/servers', '/settings', '/health',
])

function isResident(item: NavItem): boolean {
  return RESIDENT_PATHS.has(item.path)
}

/** 手动展开的分组：记 localStorage（与折叠态同一口径），刷新后保持 */
const NAV_EXPANDED_GROUPS_KEY = 'aetrix.admin.nav_expanded_groups'
const expandedGroups = ref<Set<string>>(new Set())
try {
  const raw = localStorage.getItem(NAV_EXPANDED_GROUPS_KEY)
  if (raw) {
    const arr = JSON.parse(raw)
    if (Array.isArray(arr)) {
      expandedGroups.value = new Set(arr.filter((x): x is string => typeof x === 'string'))
    }
  }
} catch {
  /* 存取不可用时不拦使用，本次会话内仍可展开 */
}

function toggleGroupExpanded(group: NavGroup) {
  const next = new Set(expandedGroups.value)
  if (next.has(group.title)) next.delete(group.title)
  else next.add(group.title)
  expandedGroups.value = next
  try {
    localStorage.setItem(NAV_EXPANDED_GROUPS_KEY, JSON.stringify([...next]))
  } catch {
    /* 写不进去不影响本次切换 */
  }
}

/** 当前路由对应的导航项（isActive 与高亮同一口径） */
const activeItem = computed<NavItem | undefined>(() => {
  for (const group of navGroups) {
    const item = group.items.find((i) => isActive(i.path))
    if (item) return item
  }
  return undefined
})

/** 某组是否展开：手动展开，或当前路由落在该组被收起的项上（自动展开，
 * 不许出现「人在某页但菜单里找不到它」的状态） */
function isGroupExpanded(group: NavGroup): boolean {
  if (expandedGroups.value.has(group.title)) return true
  return activeGroup.value === group && !!activeItem.value && !isResident(activeItem.value)
}

/** 仅因当前页自动展开时不给收起（收了当前页就从菜单里消失了）；
 * 手动展开的随时可收。未展开时这个按钮是「展开」，不受影响。 */
function canCollapseGroup(group: NavGroup): boolean {
  if (expandedGroups.value.has(group.title)) return true
  return !(activeGroup.value === group && !!activeItem.value && !isResident(activeItem.value))
}

/** 该组本该显示的项：常驻项 +（展开时）其余全部；折叠态（68px 图标条）不显示
 * 展开入口，当前页若在收起项里，把它那一项也露出来当图标。 */
/** 插件入口显隐（G4）：工单插件禁用/卸载时菜单里不留入口；
 * 状态未回前按启用处理（与后端 /api/site/plugins 回落口径一致） */
const ticketsPluginEnabled = ref(true)

function navItems(group: NavGroup): NavItem[] {
  if (ticketsPluginEnabled.value) return group.items
  return group.items.filter((i) => i.path !== '/tickets')
}

function visibleItems(group: NavGroup): NavItem[] {
  if (isGroupExpanded(group)) return navItems(group)
  const shown = navItems(group).filter(isResident)
  if (
    navCollapsed.value
    && activeItem.value
    && navItems(group).includes(activeItem.value)
    && !isResident(activeItem.value)
  ) {
    return [...shown, activeItem.value]
  }
  return shown
}

/** 该组收进「展开全部」的项数（0 = 不显示入口） */
function hiddenCount(group: NavGroup): number {
  const items = navItems(group)
  return items.length - items.filter(isResident).length
}

const pageTitle = computed(() => (route.meta.title as string) || '管理后台')
const crumbGroup = computed(() => (activeGroup.value && activeGroup.value.title !== '概览' ? activeGroup.value.title : ''))

// ==================== 抽屉 ====================

function closeDrawer() {
  drawerOpen.value = false
}

watch([drawerOpen, isTablet], ([open, tablet]) => {
  // 抽屉打开时锁住背景滚动（否则手机上滚的是底下的内容）
  document.body.style.overflow = open && tablet ? 'hidden' : ''
})

// 窗口从窄屏拉宽到桌面：侧边栏变回常驻，抽屉状态（与背景滚动锁）一并复位
watch(isTablet, (tablet) => {
  if (!tablet) closeDrawer()
})

function onKeydown(e: KeyboardEvent) {
  // ⌘K / Ctrl+K：全局命令搜索。面板自己会处理 Esc / 方向键 / Enter，
  // 这里只管开关（开着的时候按一下是收起来）
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault()
    paletteOpen.value = !paletteOpen.value
    // 命令面板与侧边栏抽屉都是浮层：开着抽屉时开面板，先把抽屉收掉，不叠两层遮罩
    if (paletteOpen.value) closeDrawer()
    return
  }
  if (e.key === 'Escape' && !paletteOpen.value) closeDrawer()
}

// ==================== 全局命令搜索（Phase 5） ====================

const paletteOpen = ref(false)

/** 命令面板里的「常用定位」：与仪表盘 KPI 用同一套深链，落地页筛选口径一致 */
const QUICK_JUMPS: PaletteItem[] = [
  { id: 'jump-tickets', label: '待处理工单', group: '常用定位', to: '/tickets?status=open', icon: Ticket, hint: '只看进行中的工单' },
  { id: 'jump-seeks', label: '待审求片', group: '常用定位', to: '/media-seek?status=pending', icon: MessageSquareDashed, hint: '只看待审核的求片' },
  { id: 'jump-orders', label: '待支付订单', group: '常用定位', to: '/orders?status=pending', icon: Wallet, hint: '只看待支付的订单' },
  { id: 'jump-expiring', label: '7 天内到期订阅', group: '常用定位', to: '/subscriptions?status=expiring', icon: Crown, hint: '续费窗口里的会员' },
]

/** 不占导航位置的页面在命令面板里的显示（label / 图标按路径给，不许硬编码成某一页） */
const OFF_NAV_META: Record<string, { label: string; icon: unknown; keywords?: string }> = {
  '/realms': { label: '服管理', icon: RealmIcon, keywords: 'realm 服 切换' },
  '/media-library': { label: '图片与顺序', icon: ImageIcon },
}

/** 侧边栏的页面清单（含不占导航位置的 /realms 与 /media-library）——命令面板不维护第二份 */
const pageCommands = computed<PaletteItem[]>(() => {
  const items: PaletteItem[] = []
  for (const group of navGroups) {
    for (const item of group.items) {
      // 超级管理员限定的页（如客户端策略 / 系统设置）与侧边栏同一个口径：
      // 不藏起来（藏了就找不到了），但在提示里说清「进去也没用」
      const locked = Boolean(item.superOnly) && !isSuper.value
      items.push({
        id: `page-${item.path}`,
        label: item.label,
        group: group.title,
        to: item.path,
        icon: item.icon,
        hint: locked ? SUPER_ONLY_HINT : item.path,
        keywords: locked ? '仅超级管理员' : undefined,
      })
    }
  }
  for (const [path, groupTitle] of Object.entries(OFF_NAV_GROUP)) {
    const meta = OFF_NAV_META[path]
    if (!meta) continue
    items.push({
      id: `page-${path}`,
      label: meta.label,
      group: groupTitle,
      to: path,
      icon: meta.icon,
      hint: path,
      keywords: meta.keywords,
    })
  }
  return items
})

/** 外观命令的提示写「点一下会切到哪一档」，免得点完不知道变成什么了 */
const themeCommandHint = computed(() => `切到${themeNext.value.label}`)

const actionCommands = computed<PaletteItem[]>(() => [
  { id: 'act-refresh', label: '刷新当前页', group: '操作', icon: RefreshCw, hint: '重新加载整页' },
  { id: 'act-theme', label: '切换外观', group: '操作', icon: MonitorSmartphone, hint: themeCommandHint.value },
  { id: 'act-password', label: '修改密码', group: '操作', icon: KeyRound, hint: '当前管理员账号' },
  { id: 'act-magic', label: '免登录链接', group: '操作', icon: Link2, hint: '当前管理员账号' },
  { id: 'act-logout', label: '退出登录', group: '操作', icon: LogOut, hint: '清掉本地会话', danger: true },
  { id: 'act-danger', label: '危险操作', group: '操作', icon: TriangleAlert, hint: '熔断器 / 缓存 / 日志', keywords: '清理 清空 删除' },
].map((item) => ({ ...item, run: actionRun(item.id) })))

/** 动作命令统一走一张表 → 实际执行；`act-danger` 走深链（给 useQueryFilter 接住） */
function actionRun(id: string): () => void {
  if (id === 'act-refresh') return refreshPage
  if (id === 'act-theme') return cycleTheme
  if (id === 'act-password') return openPwdDialog
  if (id === 'act-magic') return openMagicDialog
  if (id === 'act-danger') return () => router.push({ name: 'Settings', query: { tab: 'danger' } })
  return logout
}

const paletteItems = computed<PaletteItem[]>(() => [
  ...(ticketsPluginEnabled.value
    ? QUICK_JUMPS
    : QUICK_JUMPS.filter((j) => j.id !== 'jump-tickets')),
  ...pageCommands.value,
  ...actionCommands.value,
])

function onPaletteRun(item: PaletteItem) {
  if (item.to) {
    // 同一页只改 query 时 vue-router 不会重建组件，所以关面板 + 让目标页自己 watch query
    router.push(item.to)
    return
  }
  item.run?.()
}

// 切路由就收起抽屉（窄屏）
watch(
  () => route.path,
  () => closeDrawer(),
)

/**
 * 当前路由的「规范路径」：别名按命中的路由记录取声明的 path，
 * 否则走别名进来的页面在侧边栏里没有高亮、也找不到所属分组。
 */
const canonicalPath = computed(() => {
  const rec = route.matched[route.matched.length - 1]
  const p = rec?.path || route.path
  return p.startsWith('/') ? p : `/${p}`
})

/** 当前页判定：仪表盘只认精确的 /，其它入口认自己及子路径 */
function isActive(path: string): boolean {
  const cur = canonicalPath.value
  if (path === '/') return cur === '/'
  return cur === path || cur.startsWith(`${path}/`)
}

function refreshPage() {
  router.go(0)
}

function logout() {
  auth.logout()
  router.push('/login')
}

// ==================== 修改密码 ====================

const pwdVisible = ref(false)
const pwdLoading = ref(false)
const pwdForm = reactive({ old_password: '', new_password: '', confirm: '' })

function openPwdDialog() {
  pwdForm.old_password = ''
  pwdForm.new_password = ''
  pwdForm.confirm = ''
  pwdVisible.value = true
}

async function submitPwd() {
  if (pwdForm.new_password.length < 6) {
    ElMessage.warning('新密码至少 6 位')
    return
  }
  if (pwdForm.new_password !== pwdForm.confirm) {
    ElMessage.warning('两次输入的新密码不一致')
    return
  }
  pwdLoading.value = true
  try {
    await changePassword({ old_password: pwdForm.old_password, new_password: pwdForm.new_password })
    ElMessage.success('密码已修改，请重新登录')
    pwdVisible.value = false
    auth.logout()
    router.push('/login')
  } catch (e) {
    ElMessage.error(toAdminError(e, '修改失败'))
  } finally {
    pwdLoading.value = false
  }
}

function onAdminCommand(cmd: string) {
  if (cmd === 'password') openPwdDialog()
  else if (cmd === 'magic') openMagicDialog()
  else if (cmd === 'logout') logout()
}

// ==================== 免登录链接 ====================

const magicVisible = ref(false)
const magicLoading = ref(false)
const magicStatus = ref<MagicLinkStatus | null>(null)
/** 生成那一刻的明文链接：只活在本弹窗打开期间，关掉即清，平时页面不回显 */
const magicFreshUrl = ref('')
/** 生成/停用是「给自己发凭据」，服务端只给超管；界面先置灰，免得点了才吃 403 */
const magicCanManage = computed(() => !!auth.admin?.is_super)

function fmtMagicTime(raw: string | null | undefined): string {
  if (!raw) return '从未'
  return formatServerTime(raw, true) || '从未'
}

async function loadMagicStatus() {
  magicLoading.value = true
  try {
    magicStatus.value = await fetchMagicLinkStatus()
  } catch (e) {
    ElMessage.error(toAdminError(e, '读取免登录链接状态失败'))
  } finally {
    magicLoading.value = false
  }
}

function openMagicDialog() {
  magicFreshUrl.value = ''
  magicVisible.value = true
  void loadMagicStatus()
}

async function submitGenerateMagic() {
  if (magicStatus.value?.state === 'active') {
    // 重新生成会让旧链接立即失效：二次确认，防手滑把已存好的链接作废
    try {
      await ElMessageBox.confirm(
        '重新生成后，旧链接会立即失效，只有新链接能用。确定要重新生成吗？',
        '重新生成免登录链接',
        { confirmButtonText: '重新生成', cancelButtonText: '取消', type: 'warning' },
      )
    } catch {
      return
    }
  }
  magicLoading.value = true
  try {
    const res = await generateMagicLink()
    // 后端按 site_url 拼绝对地址；站点地址未配置时回的是相对路径，按当前源补全
    magicFreshUrl.value = res.url.startsWith('http')
      ? res.url
      : `${window.location.origin}${res.url}`
    ElMessage.success('免登录链接已生成，只显示这一次，请妥善保存')
    await loadMagicStatus()
  } catch (e) {
    ElMessage.error(toAdminError(e, '生成免登录链接失败'))
  } finally {
    magicLoading.value = false
  }
}

async function submitDisableMagic() {
  try {
    await ElMessageBox.confirm(
      '停用后，这条免登录链接将不能再进入后台（之后可以重新生成）。确定停用吗？',
      '停用免登录链接',
      { confirmButtonText: '停用', cancelButtonText: '取消', type: 'warning' },
    )
  } catch {
    return
  }
  magicLoading.value = true
  try {
    await disableMagicLink()
    magicFreshUrl.value = ''
    ElMessage.success('免登录链接已停用')
    await loadMagicStatus()
  } catch (e) {
    ElMessage.error(toAdminError(e, '停用免登录链接失败'))
  } finally {
    magicLoading.value = false
  }
}

async function copyMagicUrl() {
  try {
    await navigator.clipboard.writeText(magicFreshUrl.value)
    ElMessage.success('链接已复制')
  } catch {
    ElMessage.warning('复制失败，请手动选中链接复制')
  }
}

// ==================== 当前服（多服运营）====================

/** 切换当前服：各页的作用域跟着切，所以切完整页重载一次，避免停在旧服的数据上 */
async function onRealmCommand(cmd: number | string) {
  if (cmd === '__manage') {
    router.push('/realms')
    return
  }
  const id = Number(cmd)
  if (!id || id === realm.activeId) return
  try {
    await realm.switchTo(id)
    ElMessage.success(`已切换到「${realm.activeName() || id}」`)
    window.setTimeout(() => window.location.reload(), 400)
  } catch {
    /* 拦截器已提示 */
  }
}

const initial = computed(() => (auth.admin?.username || 'A').charAt(0).toUpperCase())

/**
 * 当前项滚入视野（菜单精简追加）：路由落在收起项上时组会自动展开，但该项仍可能在侧栏
 * 可视区之下（比如 /codes 的「码管理」）；只在必要时滚（block: 'nearest'），本来就
 * 看得见的项不动。展开是 localStorage 持久化的，刷新后同样处理。
 */
function scrollActiveIntoView() {
  nextTick(() => {
    document.querySelector('.nav-item.active')?.scrollIntoView({ block: 'nearest' })
  })
}

onMounted(() => {
  window.addEventListener('keydown', onKeydown)
  // 插件入口显隐（工单）：状态接口失败时 fetchPluginStates 回落空表、
  // 缺失即按启用处理，不会误藏
  void fetchPluginStates().then((states) => {
    const s = states['aetrix.tickets']
    if (s) ticketsPluginEnabled.value = s.enabled
  })
  // 当前服（服务端 active_realm_id 是权威来源）；失败不阻断后台，只是顶栏不显示服名
  realm.load().catch(() => undefined)
  // 管理员身份已由路由守卫里的 auth.ensureSession() 向 /auth/me 核对过（一次页面加载一次），
  // 这里不再重复请求一遍
  scrollActiveIntoView()
})

watch(() => route.path, () => scrollActiveIntoView())

onUnmounted(() => {
  window.removeEventListener('keydown', onKeydown)
  document.body.style.overflow = ''
})
</script>

<template>
  <div class="shell admin-layout" :class="{ 'nav-collapsed': navCollapsed }">
    <!-- 抽屉遮罩（窄屏点它关闭） -->
    <transition name="mask">
      <div v-if="drawerOpen" class="shell-mask" @click="closeDrawer" />
    </transition>

    <!-- 侧边栏：宽屏常驻，≤1024px 变抽屉 -->
    <aside
      ref="sidebarRef"
      class="sidebar"
      :class="{ open: drawerOpen }"
      :role="isTablet ? 'dialog' : undefined"
      :aria-modal="isTablet ? 'true' : undefined"
      aria-label="管理导航"
    >
      <!-- 品牌：与用户端 AppHeader 同一套——彩虹品牌标 + 无衬线站名（ax 口径） -->
      <div class="brand">
        <RouterLink to="/" class="brand-link">
          <span class="brand-mark">
            <img v-if="branding.logo_url" :src="branding.logo_url" :alt="branding.site_name" />
            <span v-else class="brand-mark__fallback"><BrandMark /></span>
          </span>
          <span class="brand-text">
            <strong class="brand-name">{{ siteName() }}</strong>
            <span class="brand-sub">管理控制台</span>
          </span>
        </RouterLink>
        <button class="round-btn brand-close" aria-label="关闭菜单" @click="closeDrawer">
          <X :size="17" />
        </button>
      </div>

      <nav class="nav" aria-label="后台页面">
        <section v-for="group in navGroups" :key="group.title" class="nav-section">
          <h2 class="nav-eyebrow">{{ group.title }}</h2>
          <RouterLink
            v-for="item in visibleItems(group)"
            :key="item.path"
            :to="item.path"
            class="nav-item"
            :class="{ active: isActive(item.path) }"
            :aria-current="isActive(item.path) ? 'page' : undefined"
            :title="navCollapsed ? item.label : undefined"
            @click="closeDrawer"
          >
            <component :is="item.icon" :size="18" class="nav-icon" />
            <span class="nav-label">{{ item.label }}</span>
            <Lock v-if="item.superOnly && !isSuper" :size="12" class="nav-super" :title="SUPER_ONLY_HINT" />
          </RouterLink>
          <!-- 组内展开（改版批 0+1）：默认只显示常驻项，其余收进这里；当前路由
               在收起项上时该组自动展开，收起按钮随之置灰（见 canCollapseGroup）。 -->
          <button
            v-if="hiddenCount(group) > 0"
            type="button"
            class="nav-expand-toggle"
            :disabled="isGroupExpanded(group) && !canCollapseGroup(group)"
            :title="isGroupExpanded(group) && !canCollapseGroup(group) ? '当前页在展开项中，离开本页后可收起' : undefined"
            :aria-expanded="isGroupExpanded(group)"
            @click="toggleGroupExpanded(group)"
          >
            <ChevronDown v-if="!isGroupExpanded(group)" :size="14" />
            <ChevronUp v-else :size="14" />
            <span>{{ isGroupExpanded(group) ? '收起' : `展开全部（${hiddenCount(group)} 项）` }}</span>
          </button>
        </section>
      </nav>

      <div class="sidebar-foot">
        <div class="who" :title="navCollapsed ? `${auth.admin?.username || '管理员'} · ${roleLabel}` : undefined">
          <span class="avatar who-avatar">{{ initial }}</span>
          <div class="who-info">
            <div class="who-name">{{ auth.admin?.username || '管理员' }}</div>
            <div class="who-role">{{ roleLabel }}</div>
          </div>
        </div>
        <div class="foot-links">
          <button class="foot-link" :title="navCollapsed ? '修改密码' : undefined" @click="openPwdDialog">
            <KeyRound :size="15" />修改密码
          </button>
          <a class="foot-link" href="/" :title="navCollapsed ? '回到前台' : undefined">
            <ExternalLink :size="15" />回到前台
          </a>
          <button class="foot-link danger" :title="navCollapsed ? '退出登录' : undefined" @click="logout">
            <LogOut :size="15" />退出登录
          </button>
        </div>
        <div class="foot-version">{{ siteName() }} {{ APP_VERSION }}</div>
      </div>
    </aside>

    <!-- 主区域 -->
    <div class="main">
      <!-- 顶栏：玻璃壳（批 1 · ax 口径，同用户端 AxTopBar 玻璃底） -->
      <header class="topbar">
        <button class="round-btn menu-btn" aria-label="打开菜单" @click="drawerOpen = true">
          <Menu :size="18" />
        </button>

        <!-- 桌面：折叠 / 展开侧边栏（折叠态只留图标，状态记在本地） -->
        <button
          class="round-btn collapse-btn"
          :title="navCollapsed ? '展开导航' : '折叠导航'"
          :aria-label="navCollapsed ? '展开导航' : '折叠导航'"
          :aria-expanded="!navCollapsed"
          @click="toggleNavCollapsed"
        >
          <PanelLeftOpen v-if="navCollapsed" :size="17" />
          <PanelLeftClose v-else :size="17" />
        </button>

        <div class="topbar-title">
          <span v-if="crumbGroup" class="topbar-crumb">{{ crumbGroup }}</span>
          <h1>{{ pageTitle }}</h1>
        </div>

        <div class="topbar-actions">
          <!-- 命令搜索：桌面带 ⌘K 提示，手机只留图标 -->
          <button
            class="cmd-btn"
            title="命令搜索（⌘K / Ctrl+K）"
            aria-label="命令搜索"
            @click="paletteOpen = true; closeDrawer()"
          >
            <Search :size="15" />
            <span class="cmd-btn-text">搜索页面或操作</span>
            <kbd class="cmd-btn-kbd">⌘K</kbd>
          </button>

          <!-- 当前服：面板可以同时运营多个服，切完各页的作用域跟着走 -->
          <el-dropdown v-if="realm.realms.length" trigger="click" @command="onRealmCommand">
            <button class="realm-chip" aria-label="切换当前服">
              <RealmIcon :size="15" />
              <span class="realm-chip-name">{{ realm.activeName() || '当前服' }}</span>
              <ChevronDown :size="14" class="chip-chev" />
            </button>
            <template #dropdown>
              <el-dropdown-menu>
                <el-dropdown-item
                  v-for="r in realm.realms"
                  :key="r.id"
                  :command="r.id"
                  :disabled="!r.is_active && r.id !== realm.activeId"
                >
                  <CheckCircle2
                    v-if="r.id === realm.activeId"
                    :size="14"
                    style="margin-right: 6px"
                  />
                  <span v-else style="display: inline-block; width: 20px" />
                  {{ r.name }}
                  <span v-if="!r.is_active" class="realm-off">（已停用）</span>
                </el-dropdown-item>
                <el-dropdown-item divided command="__manage">管理服…</el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>

          <!-- 外观：图标即当前档（跟随系统 / 白日 / 黑暗），点一下轮换一档；
               手动指定档 = 彩虹主按钮缩小版，跟随系统 = 中性底 + 主色细环 -->
          <button
            class="round-btn theme-btn"
            :class="{ auto: themePreference === 'system' }"
            :title="themeTitle"
            :aria-label="themeTitle"
            @click="cycleTheme"
          >
            <MonitorSmartphone v-if="themePreference === 'system'" :size="17" />
            <Sun v-else-if="themePreference === 'light'" :size="17" />
            <Moon v-else :size="17" />
          </button>
          <button class="round-btn refresh-btn" title="刷新当前页" aria-label="刷新当前页" @click="refreshPage">
            <RefreshCw :size="17" />
          </button>
          <el-dropdown trigger="click" @command="onAdminCommand">
            <button class="round-btn admin-btn" :aria-label="`${auth.admin?.username || '管理员'} · 管理员菜单`" :title="auth.admin?.username || '管理员'">
              <span class="avatar">{{ initial }}</span>
            </button>
            <template #dropdown>
              <div class="admin-menu-head">
                <span class="admin-menu-name">{{ auth.admin?.username || '管理员' }}</span>
                <span class="admin-menu-role">{{ roleLabel }}</span>
              </div>
              <el-dropdown-menu>
                <el-dropdown-item command="password">
                  <KeyRound :size="15" style="margin-right: 8px" />修改密码
                </el-dropdown-item>
                <el-dropdown-item command="magic">
                  <Link2 :size="15" style="margin-right: 8px" />免登录链接
                </el-dropdown-item>
                <el-dropdown-item command="logout" divided>
                  <LogOut :size="15" style="margin-right: 8px" />退出登录
                </el-dropdown-item>
              </el-dropdown-menu>
            </template>
          </el-dropdown>
        </div>
      </header>

      <main class="content admin-content">
        <RouterView />
      </main>
    </div>

    <CommandPalette
      v-model="paletteOpen"
      :items="paletteItems"
      @run="onPaletteRun"
    />

    <el-dialog v-model="pwdVisible" title="修改密码" width="min(420px, 92vw)">
      <el-form label-position="top" @submit.prevent>
        <el-form-item label="当前密码">
          <el-input v-model="pwdForm.old_password" type="password" show-password placeholder="请输入当前密码" />
        </el-form-item>
        <el-form-item label="新密码">
          <el-input v-model="pwdForm.new_password" type="password" show-password placeholder="至少 6 位" />
        </el-form-item>
        <el-form-item label="确认新密码">
          <el-input v-model="pwdForm.confirm" type="password" show-password placeholder="再次输入新密码" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="pwdVisible = false">取消</el-button>
        <el-button type="primary" :loading="pwdLoading" @click="submitPwd">确认修改</el-button>
      </template>
    </el-dialog>

    <el-dialog
      v-model="magicVisible"
      title="免登录链接"
      width="min(480px, 92vw)"
      @closed="magicFreshUrl = ''"
    >
      <div v-loading="magicLoading">
        <p style="margin: 0 0 16px; line-height: 1.6">
          凭这条链接可以直接进入管理后台（进入的是你当前这个账号），不用输账号密码。
          请像密码一样保管，不要发给任何人；怀疑泄露时重新生成，旧链接会立即失效。
        </p>
        <el-form label-position="top" @submit.prevent>
          <el-form-item label="当前状态">
            <span v-if="magicStatus?.state === 'active'">
              已启用 · 绑定账号 {{ magicStatus.username }} · 生成于
              {{ fmtMagicTime(magicStatus.created_at) }} · 上次使用
              {{ fmtMagicTime(magicStatus.last_used_at) }}
            </span>
            <span v-else-if="magicStatus?.state === 'disabled'">已停用</span>
            <span v-else>未生成</span>
          </el-form-item>
          <el-form-item v-if="magicFreshUrl" label="你的免登录链接（只显示这一次）">
            <el-input v-model="magicFreshUrl" readonly>
              <template #append>
                <el-button @click="copyMagicUrl">复制</el-button>
              </template>
            </el-input>
          </el-form-item>
          <p v-if="!magicCanManage" style="margin: 0; line-height: 1.6">
            生成 / 停用免登录链接需要「超级管理员」角色，当前账号只能查看状态。
          </p>
        </el-form>
      </div>
      <template #footer>
        <el-button
          v-if="magicStatus?.state === 'active'"
          type="danger"
          plain
          :disabled="!magicCanManage"
          @click="submitDisableMagic"
        >
          停用
        </el-button>
        <el-button
          type="primary"
          :loading="magicLoading"
          :disabled="!magicCanManage"
          @click="submitGenerateMagic"
        >
          {{ magicStatus?.state === 'active' ? '重新生成' : '生成链接' }}
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.shell {
  display: flex;
  min-height: 100vh;
  min-height: 100dvh;
  background-color: var(--au-bg);
  /* 顶部彩虹光晕（批 1 · ax 口径）：用户端 LoginView 同配方——四角淡彩径向光，
     壳里只留顶部两枚（粉＋天蓝），fixed 附着视口、随滚动钉在顶部；底色仍是
     --au-bg，background-image 只叠光晕层，不盖底色。 */
  background-image:
    radial-gradient(600px 420px at 12% 4%, rgba(246, 205, 190, 0.13), transparent 70%),
    radial-gradient(560px 400px at 88% 10%, rgba(160, 195, 245, 0.13), transparent 70%);
  background-attachment: fixed;
}
html[data-theme='light'] .shell {
  background-image:
    radial-gradient(600px 420px at 12% 4%, var(--ax-blob-peach), transparent 70%),
    radial-gradient(560px 400px at 88% 10%, var(--ax-blob-sky), transparent 70%);
}

/* ==================== 圆形图标按钮（同用户端 AppHeader .round-btn） ==================== */
.round-btn {
  position: relative;
  width: 38px;
  height: 38px;
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0;
  border: 1px solid var(--au-border);
  border-radius: var(--au-r-full);
  background: var(--au-surface);
  color: var(--au-text-2);
  cursor: pointer;
  transition: background var(--au-fast) var(--au-ease),
    border-color var(--au-fast) var(--au-ease),
    color var(--au-fast) var(--au-ease);
}

.round-btn:hover {
  color: var(--au-text);
  background: var(--au-surface-2);
  border-color: var(--au-border-strong);
}

.round-btn:active { transform: scale(0.96); }

.round-btn:focus-visible {
  outline: 2px solid var(--au-border-focus);
  outline-offset: 2px;
}

/* 外观按钮：手动档 = 彩虹主按钮缩小版（细彩虹环＋玻璃底，同 .au-btn-primary
   配方）；跟随系统 = 中性底 + 主色细环 */
.theme-btn.auto { border-color: var(--au-primary-border); }
.theme-btn.auto:hover { border-color: var(--au-primary); }

.round-btn.theme-btn:not(.auto) {
  position: relative;
  border: 1.5px solid transparent;
  background: linear-gradient(var(--ax-glass-btn-d), var(--ax-glass-btn-d));
  color: #ffffff;
  box-shadow: var(--ax-shadow-sheet);
  backdrop-filter: var(--ax-glass-filter);
  -webkit-backdrop-filter: var(--ax-glass-filter);
}
.round-btn.theme-btn:not(.auto)::before {
  content: "";
  position: absolute;
  inset: 0;
  border-radius: inherit;
  padding: var(--ax-rainbow-border-w);
  background: var(--ax-rainbow);
  -webkit-mask: linear-gradient(#fff 0 0) content-box, linear-gradient(#fff 0 0);
  -webkit-mask-composite: xor;
  mask: linear-gradient(#fff 0 0) content-box, linear-gradient(#fff 0 0);
  mask-composite: exclude;
  pointer-events: none;
}
html[data-theme='light'] .round-btn.theme-btn:not(.auto) {
  background: var(--ax-rainbow-soft);
  color: #111111;
  box-shadow:
    inset 0 1px 0 rgba(255, 255, 255, 0.65),
    var(--ax-shadow-card-l);
}

.round-btn.theme-btn:not(.auto):hover {
  filter: brightness(1.08);
  color: #ffffff;
}
html[data-theme='light'] .round-btn.theme-btn:not(.auto):hover {
  color: #111111;
}

/* 头像：主色实底 + 白字（--au-primary 已是 ax 链接蓝，见 ax-admin.css） */
.avatar {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  border-radius: var(--au-r-full);
  background: var(--au-primary);
  color: var(--au-on-primary);
  font-size: var(--ax-fs-aux);
  font-weight: 700;
}

.admin-btn { padding: 0; }

/* ==================== 侧边栏 ==================== */
/* 侧边栏：玻璃壳（批 1 · ax 口径，同用户端 AxNavPill 玻璃胶囊配方：
   半透底 + blur/saturate + 玻璃边；内高光与柔影由 --ax-glass-* 令牌层给，
   抽屉态（≤1024px）同配方，阴影仍走 --au-shadow-2） */
.sidebar {
  position: fixed;
  inset: 0 auto 0 0;
  width: var(--sidebar-w);
  display: flex;
  flex-direction: column;
  background: var(--ax-glass-d);
  border-right: 1px solid var(--ax-glass-border);
  backdrop-filter: var(--ax-glass-filter);
  -webkit-backdrop-filter: var(--ax-glass-filter);
  z-index: var(--z-sticky);
  /* 桌面折叠 / 展开时宽度平滑过渡（≤1024 的抽屉过渡在响应式段里覆盖本条） */
  transition: width var(--au-med) var(--au-ease);
}
html[data-theme='light'] .sidebar {
  background: var(--ax-glass-l);
  border-right-color: var(--ax-glass-border-l);
}

.brand {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 0 14px 0 18px;
  min-height: 62px;
  border-bottom: 1px solid var(--au-border);
}

.brand-link {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  text-decoration: none;
}

.brand-mark {
  width: 26px;
  height: 26px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: var(--au-r-sm);
  color: var(--au-primary);
}

.brand-mark img {
  width: 100%;
  height: 100%;
  object-fit: contain;
  border-radius: inherit;
}

.brand-mark__fallback {
  width: 17px;
  height: 17px;
  flex: none;
  /* 品牌标定版口径：深色面上 A 为白色，不随管理端主色染色 */
  color: #ffffff;
}

.brand-text { display: flex; flex-direction: column; min-width: 0; line-height: 1.2; }

/* 品牌字：字号/字重/字距/大小写口径在 ax-admin.css 壳模具（无衬线 16px/800），
   此处只管字体族（--au-font-serif 已被模具层重映射为无衬线栈）、颜色与溢出 */
.brand-name {
  font-family: var(--au-font-serif);
  color: var(--au-text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.brand-sub {
  margin-top: 2px;
  font-size: var(--ax-fs-micro);
  font-weight: 600;
  letter-spacing: 0.24em;
  color: var(--au-primary);
}

.brand-close { display: none; margin-left: auto; width: 34px; height: 34px; }

.nav {
  flex: 1;
  padding: 6px 10px 12px;
  overflow-y: auto;
  overscroll-behavior: contain;
  /* 侧栏细滚动条（玻璃质感） */
  scrollbar-width: thin;
  scrollbar-color: var(--au-border-strong) transparent;
}
.nav::-webkit-scrollbar { width: 8px; }
.nav::-webkit-scrollbar-track { background: transparent; }
.nav::-webkit-scrollbar-thumb {
  background: var(--au-border-strong);
  border-radius: var(--au-r-full);
  border: 2px solid transparent;
  background-clip: content-box;
}

.nav-section { padding-top: 14px; }

/* 分区眉题：字号/字重/字距/颜色口径在 ax-admin.css 壳模具（13px/600/三级字），
   此处只管边距与字体族 */
.nav-eyebrow {
  margin: 0 0 4px;
  padding: 0 12px;
  font-family: var(--au-font-sans);
}

.nav-item {
  position: relative;
  display: flex;
  align-items: center;
  gap: 10px;
  border: 1px solid transparent;
  color: var(--au-text-3);
  font-weight: 500;
  letter-spacing: 0.02em;
  text-decoration: none;
  transition: background var(--au-fast) var(--au-ease), color var(--au-fast) var(--au-ease),
    border-color var(--au-fast) var(--au-ease);
}

.nav-item + .nav-item { margin-top: 1px; }

.nav-icon { flex-shrink: 0; color: var(--au-text-4); transition: color var(--au-fast) var(--au-ease); }

/* 悬停：淡白罩（同用户端 AxNavPill 导航项悬停口径） */
.nav-item:hover { color: var(--au-text); background: rgba(255, 255, 255, 0.08); }
html[data-theme='light'] .nav-item:hover { background: rgba(17, 17, 17, 0.06); }
.nav-item:hover .nav-icon { color: var(--au-text-2); }

.nav-item:focus-visible {
  outline: 2px solid var(--au-border-focus);
  outline-offset: -2px;
}

/* 当前页：正文色 + 玻璃胶囊 + 彩虹指示点（底色/描边/点的颜色口径在
   ax-admin.css 壳模具，见该文件「激活态」一节；此处只管字色/字重与点的尺寸位置） */
.nav-item.active {
  color: var(--au-text);
  font-weight: 600;
}

.nav-item.active .nav-icon { color: var(--au-primary); }

.nav-item.active::after {
  content: '';
  position: absolute;
  right: 12px;
  top: 50%;
  width: 5px;
  height: 5px;
  margin-top: -2.5px;
  border-radius: 50%;
}

.nav-label { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.nav-super { color: var(--au-text-4); flex-shrink: 0; }
.nav-item.active .nav-super { margin-right: 12px; }

/* 组内展开入口（改版批 0+1）：默认只显示常驻项，其余收进组底这一个入口。
   虚线描边 + 三级字，与导航项同圆角（--ax-radius-navitem）；仅因当前页
   自动展开时置灰（收了当前页就从菜单里消失了）。折叠态（68px 图标条）
   不显示入口，常驻项 + 当前页图标已在上面。 */
.nav-expand-toggle {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  width: 100%;
  min-height: 36px;
  padding: 6px 12px;
  margin-top: 2px;
  border: 1px dashed var(--au-border-strong);
  border-radius: var(--ax-radius-navitem);
  background: transparent;
  color: var(--au-text-3);
  font-size: var(--ax-fs-aux-sm);
  font-weight: 600;
  cursor: pointer;
  transition: background var(--au-fast) var(--au-ease), color var(--au-fast) var(--au-ease),
    border-color var(--au-fast) var(--au-ease);
}
.nav-expand-toggle:hover { background: var(--au-surface); color: var(--au-text); border-color: var(--au-text-4); }
.nav-expand-toggle:disabled { opacity: 0.55; cursor: not-allowed; }
.nav-expand-toggle:focus-visible { outline: 2px solid var(--au-border-focus); outline-offset: 2px; }
.nav-collapsed .nav-expand-toggle { display: none; }

.sidebar-foot {
  padding: 12px;
  border-top: 1px solid var(--au-border);
  padding-bottom: calc(12px + env(safe-area-inset-bottom));
}

.who {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 4px 4px 12px;
}

.who-avatar { width: 34px; height: 34px; flex-shrink: 0; }

.who-info { flex: 1; min-width: 0; }
.who-name { font-size: var(--ax-fs-aux); font-weight: 600; color: var(--au-text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.who-role { font-size: var(--ax-fs-aux-sm); color: var(--au-text-3); }

.foot-links { display: flex; flex-direction: column; gap: 1px; }

.foot-link {
  display: flex;
  align-items: center;
  gap: 10px;
  width: 100%;
  padding: 8px 12px;
  border: none;
  border-radius: var(--au-r-md);
  background: transparent;
  color: var(--au-text-3);
  font-size: var(--ax-fs-aux);
  text-align: left;
  text-decoration: none;
  transition: background var(--au-fast) var(--au-ease), color var(--au-fast) var(--au-ease);
}

.foot-link:hover { background: var(--au-surface); color: var(--au-text); }
.foot-link.danger:hover { background: var(--au-danger-soft); color: var(--au-danger); }

.foot-version {
  margin-top: 8px;
  padding: 0 12px;
  font-size: var(--ax-fs-micro);
  color: var(--au-text-4);
  letter-spacing: 0.06em;
}

/* ==================== 主区域 ==================== */
.main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  margin-left: var(--sidebar-w);
  /* 与侧边栏宽度同拍过渡：折叠时内容区平滑让位，不跳动 */
  transition: margin-left var(--au-med) var(--au-ease);
}

/* 折叠切换按钮只在桌面出现（≤1024 是抽屉，用 menu-btn） */
.collapse-btn { display: none; }

/* 顶栏：玻璃壳（批 1 · ax 口径，同用户端 AxTopBar 玻璃底）：半透底 +
   blur/saturate + 玻璃底边；滚过去的内容透过毛玻璃仍可读、字不糊。 */
.topbar {
  position: sticky;
  top: 0;
  z-index: var(--z-float);
  display: flex;
  align-items: center;
  gap: 12px;
  min-height: 62px;
  padding: 0 24px;
  padding-top: env(safe-area-inset-top);
  background: var(--ax-glass-d);
  border-bottom: 1px solid var(--ax-glass-border);
  backdrop-filter: var(--ax-glass-filter);
  -webkit-backdrop-filter: var(--ax-glass-filter);
  transition: border-color var(--au-fast) var(--au-ease);
}
html[data-theme='light'] .topbar {
  background: var(--ax-glass-l);
  border-bottom-color: var(--ax-glass-border-l);
}
/* ui/beautify-20261018：滚动态钩子——当前无 JS 接线（<script> 不许动），类暂不会被切换 */
.topbar.is-scrolled {
  border-bottom-color: var(--au-border-strong);
}

.topbar-title { display: flex; flex-direction: column; justify-content: center; min-width: 0; line-height: 1.2; }

/* 顶栏标题：字号/字重/字距口径在 ax-admin.css 壳模具（20px/800），此处只管
   字体族（--au-font-serif 已重映射为无衬线栈）、颜色与溢出 */
.topbar-title h1 {
  margin: 0;
  font-family: var(--au-font-serif);
  color: var(--au-text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 面包屑：眉题样式，压在标题上方 */
.topbar-crumb {
  font-size: var(--ax-fs-micro);
  font-weight: 600;
  letter-spacing: 0.2em;
  color: var(--au-primary);
  margin-bottom: 2px;
}

.topbar-actions { margin-left: auto; display: flex; align-items: center; gap: 10px; flex-shrink: 0; }

/* 命令搜索入口：玻璃胶囊（批 1 · ax 口径，同用户端 AxNavPill 玻璃胶囊配方） */
.cmd-btn {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  height: 38px;
  min-width: 220px;
  padding: 0 8px 0 12px;
  border: 1px solid var(--ax-glass-border);
  border-radius: var(--au-r-full);
  background: var(--ax-glass-d);
  backdrop-filter: var(--ax-glass-filter);
  -webkit-backdrop-filter: var(--ax-glass-filter);
  color: var(--au-text-4);
  font: inherit;
  font-size: var(--ax-fs-aux);
  cursor: pointer;
  transition: border-color var(--au-fast) var(--au-ease), color var(--au-fast) var(--au-ease);
}
html[data-theme='light'] .cmd-btn {
  background: var(--ax-glass-l);
  border-color: var(--ax-glass-border-l);
}
.cmd-btn:hover { border-color: var(--au-border-strong); color: var(--au-text-2); }
.cmd-btn:focus-visible { outline: 2px solid var(--au-border-focus); outline-offset: 2px; }
.cmd-btn-text { flex: 1; text-align: left; }
.cmd-btn-kbd {
  padding: 0 6px;
  border: 1px solid var(--au-border);
  border-radius: var(--radius-xs, 6px);
  background: var(--au-surface);
  color: var(--au-text-3);
  font-family: var(--font-mono);
  font-size: var(--ax-fs-micro);
  line-height: 1.8;
}

/* 当前服：玻璃胶囊（批 1 · ax 口径，同 .cmd-btn） */
.realm-chip {
  display: flex;
  align-items: center;
  gap: 7px;
  height: 38px;
  padding: 0 12px;
  border-radius: var(--au-r-full);
  border: 1px solid var(--ax-glass-border);
  background: var(--ax-glass-d);
  backdrop-filter: var(--ax-glass-filter);
  -webkit-backdrop-filter: var(--ax-glass-filter);
  color: var(--au-text-2);
  font-size: var(--ax-fs-aux);
  font-weight: 500;
  transition: border-color var(--au-fast) var(--au-ease), color var(--au-fast) var(--au-ease);
}
html[data-theme='light'] .realm-chip {
  background: var(--ax-glass-l);
  border-color: var(--ax-glass-border-l);
}
.realm-chip svg:first-child { color: var(--au-primary); }
.realm-chip:hover { border-color: var(--au-primary-border); color: var(--au-text); }
.realm-chip-name { max-width: 140px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chip-chev { color: var(--au-text-4); }
.realm-off { color: var(--au-text-4); font-size: var(--ax-fs-aux-sm); }

/* 管理员菜单头（下拉是 Teleport 出去的，这里用 :global 才能命中） */
:global(.admin-menu-head) {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 12px 18px 8px;
  border-bottom: 1px solid var(--au-border);
}
:global(.admin-menu-name) { font-family: var(--au-font-serif); font-weight: 700; color: var(--au-text); font-size: var(--ax-fs-caption); }
:global(.admin-menu-role) { font-size: var(--ax-fs-aux-sm); color: var(--au-text-3); }

.content {
  flex: 1;
  width: 100%;
  max-width: 1440px;
  margin: 0 auto;
  padding: 24px;
}

/* 抽屉遮罩 */
.shell-mask {
  position: fixed;
  inset: 0;
  z-index: calc(var(--z-sticky) - 1);
  background: var(--au-scrim);
}

.mask-enter-active,
.mask-leave-active { transition: opacity var(--au-med) var(--au-ease); }
.mask-enter-from,
.mask-leave-to { opacity: 0; }

/* ==================== 响应式 ==================== */

/* ≤1024px（平板 / 小窗）：侧边栏收成抽屉 */
@media (max-width: 1024px) {
  .sidebar {
    z-index: var(--z-modal);
    transform: translateX(-100%);
    visibility: hidden;
    transition: transform var(--au-med) var(--au-ease), visibility var(--au-med) var(--au-ease);
    box-shadow: var(--au-shadow-2);
  }

  .sidebar.open { transform: translateX(0); visibility: visible; }

  .brand-close { display: inline-flex; }
  .main { margin-left: 0; }
  .content { padding: 18px; }
  .cmd-btn { min-width: 0; }
}

@media (min-width: 1025px) {
  .menu-btn { display: none; }
  .collapse-btn { display: inline-flex; }
  .sidebar { visibility: visible; }

  /* ===== 折叠态（仅桌面）：侧栏收成 68px 图标条，文字靠 title 悬停提示 ===== */
  .shell.nav-collapsed .sidebar { width: 68px; }
  .shell.nav-collapsed .main { margin-left: 68px; }

  .shell.nav-collapsed .brand { padding: 0; justify-content: center; }
  .shell.nav-collapsed .brand-link { gap: 0; }
  .shell.nav-collapsed .brand-text { display: none; }

  .shell.nav-collapsed .nav { padding: 6px 8px 12px; }
  .shell.nav-collapsed .nav-section { padding-top: 10px; }
  /* 分区眉题藏掉，改用一条发丝线分隔各组（图标条里再写小字只剩噪音） */
  .shell.nav-collapsed .nav-eyebrow { display: none; }
  .shell.nav-collapsed .nav-section + .nav-section { border-top: 1px solid var(--au-border); margin-top: 4px; }

  .shell.nav-collapsed .nav-item { justify-content: center; padding: 9px 0; gap: 0; }
  .shell.nav-collapsed .nav-label,
  .shell.nav-collapsed .nav-super { display: none; }
  /* 当前页指示灯在图标条里改挂图标右上角，不再占右缘位置 */
  .shell.nav-collapsed .nav-item.active::after { right: 6px; top: 6px; margin-top: 0; }

  .shell.nav-collapsed .sidebar-foot { padding: 12px 8px calc(12px + env(safe-area-inset-bottom)); }
  .shell.nav-collapsed .who { justify-content: center; padding: 4px 0 12px; }
  .shell.nav-collapsed .who-info { display: none; }
  .shell.nav-collapsed .foot-link { justify-content: center; padding: 9px 0; gap: 0; font-size: 0; }
  .shell.nav-collapsed .foot-version { display: none; }
}

/* 手机 */
@media (max-width: 768px) {
  .topbar { padding: 0 12px; padding-top: env(safe-area-inset-top); gap: 8px; min-height: 56px; }
  /* 顶栏标题字号由 ax-admin.css 壳模具统一管（20px，含手机宽——原 scoped
     17px 覆盖因特异性低于模具从未生效，批 1 实测 computed 20px 后删除） */
  .topbar-crumb { display: none; }
  .topbar-actions { gap: 6px; }
  .round-btn { width: 36px; height: 36px; }
  /* 手机：搜索只留放大镜图标；刷新收起（浏览器自己就能刷新），顶栏留给服切换与账号 */
  .cmd-btn { width: 36px; height: 36px; padding: 0; justify-content: center; }
  .cmd-btn-text,
  .cmd-btn-kbd,
  .refresh-btn { display: none; }
  .realm-chip { height: 36px; padding: 0 10px; }
  .realm-chip-name { max-width: 84px; }
  .content { padding: 12px 12px calc(28px + env(safe-area-inset-bottom)); }
  .nav-item { padding: 10px 12px; }
}
</style>
