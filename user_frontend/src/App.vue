<script setup lang="ts">
import { RouterView, useRoute, useRouter } from 'vue-router'
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import Toast from '@/components/Toast.vue'
import AppHeader from '@/components/AppHeader.vue'
import AxTopBar from '@/components/ax/AxTopBar.vue'
import PanelTabbar from '@/components/panel/PanelTabbar.vue'
import AxAccountDock from '@/components/ax/AxAccountDock.vue'
import TgBindModal from '@/components/TgBindModal.vue'
import { useToast } from '@/composables/useToast'
import { useUserStore } from '@/stores/user'
import { usePanelStore } from '@/stores/panel'
import { refreshEmbyBaseUrl } from '@/api/emby'
import { tgApi } from '@/api/tg'

const { messages, remove, warning } = useToast()
const userStore = useUserStore()
const panelStore = usePanelStore()

/* 账号切换（含退出变 null）时清空面板缓存：新账号不许看到上一个账号的面板数据。
   watch 默认非 immediate，挂载时不触发；id 未变时回调内再跳过一次，双保险。 */
watch(
  () => userStore.user?.id ?? null,
  (id, prevId) => {
    if (id === prevId) return
    panelStore.reset()
    // 切号后按路由重载，避免面板卡空态
    if (route.path.startsWith('/server')) {
      void panelStore.loadServer(true)
    }
    // 旧发现页（loadHome 的今日/包裹/脉搏/信件面）已删除，不再预载。
  },
)
const route = useRoute()

/**
 * 全局导航壳：同一份导航定义（src/config/navigation.ts），两种断点形态：
 *
 *   ≥769px  顶栏：品牌 + 主导航（≥900px 横排、769~900px 顶栏第二行滑动选项卡）
 *   ≤768px  底部坞（PanelTabbar，纸色）：拇指区常驻 Tab 栏是移动端的肌肉记忆，
 *           条目与顶栏完全同源、不增不减；桌面 ≥769px 由 CSS 隐藏。
 *
 * 页面底部留白用 --au-dock-space 跟着坞的高度走：≥769px 为 0，≤768px 给坞让位。
 */
const showChrome = computed(
  // 登录页、ax 营销面（官网/定价，自带悬浮胶囊导航）与 404 页为独立全幅版式，
  // 不渲染全局顶栏/底坞；其余页面照旧。
  // 根路径恒为官网宣传页（RootView 分发，自带导航）：未登录与已登录
  // 进站都停这里（分场景定版），一律不叠全局壳，否则宣传页会出现
  // 双导航。
  () =>
    !['login', 'landing', 'pricing', 'not-found'].includes(route.name as string) &&
    route.path !== '/',
)

/**
 * ax 换皮批 2：办事面（/game/* 与 /shop）走 AxAccountLayout 左栏框架，
 * 全局顶栏在这些路由下不再渲染（导航由左栏承担）。
 *
 * ax 订阅/用户中心单（2026-11-13）：手机底部坞按路由区域分两套——
 * 用户中心区域渲染玻璃双页签 AxAccountDock（概览/我的），不再渲染
 * PanelTabbar；片库区域（批 3 的 isStreamArea）渲染它自己的双玻璃块，
 * 两区域路径不重叠、条件互斥，不会并存。订阅页自身有吸底结算条占底，
 * 双页签在该页隐藏（isSubscribePage）。
 * 变基对齐批 3 后，PanelTabbar 的条件应为 showChrome && !isAccountArea && !isStreamArea。
 */
/* 钱包页路径是顶层 /wallet（易支付 return_url 落点，路径不能挪），但
   形态属账号区：视图自带 AxAccountLayout，若按非账号区再叠全局顶栏与
   PanelTabbar 就是三层壳（2026-11-15 用户真机亲指），故一并算账号区。 */
const isAccountArea = computed(
  () => route.path.startsWith('/game') || route.path === '/wallet',
)
const isSubscribePage = computed(() => route.name === 'game-account-subscribe')

/**
 * ax 换皮批 3：片库面（/library*、/search、/media/*、/favorites）自带
 * 双胶囊顶栏与手机液态玻璃底部导航（StreamShell），全局顶栏与
 * PanelTabbar 在这些路由下都不再渲染，避免双导航并存。
 * 变基 2026-11-13：/play 也计入片库面（播放页隐藏全局顶栏/底坞，
 * 与 #85 web-player 全屏覆盖一致）。
 */
const isStreamArea = computed(
  () =>
    route.path === '/library' ||
    route.path.startsWith('/library/') ||
    route.path === '/search' ||
    route.path.startsWith('/media/') ||
    route.path === '/favorites' ||
    route.path === '/play' ||
    route.path.startsWith('/play/'),
)
const showHeader = computed(() => showChrome.value && !isAccountArea.value && !isStreamArea.value)

/**
 * 统一顶栏（2026-11-14 用户亲点「没固定，没统一」）：账户区在此一处
 * 挂 AxTopBar（sticky 玻璃条 + 右上「前往流媒体」常驻胶囊），各页不再
 * 自带页头品牌行——概览/我的原先各写一份（一处有彩虹边框、一处没有、
 * 都不固定）已删。标题口径照友站两页：概览用站名、「我的」页用
 * 「我的」，其余账户页一律站名（页内自有 H1，不在顶栏重复）。
 * 例外（2026-11-18）：邀请页照友站子页头形态，手机端顶栏换成
 * 「‹ 邀请好友」返回头（见下方 accountBarBackTo），桌面仍站名。
 * 账号设置页同款（2026-11-18 用户中心自查 S-1）：手机端顶栏换成
 * 「‹ 账号安全」返回头，桌面仍站名。
 * 片库面由 StreamShell 内挂同一组件（手机端），AppHeader 区由
 * AppHeader 在右侧复用同一颗胶囊，三区同形态。
 */
const accountBarTitle = computed(() =>
  route.name === 'game-account-menu'
    ? '我的'
    : route.name === 'game-account-invite'
      ? '邀请好友'
      : route.name === 'game-account-settings'
        ? '账号安全'
        : '',
)
/* 子页返回头（2026-11-18 邀请页对齐友站）：邀请页手机端顶栏出
   「‹ 邀请好友」返回头（AxTopBar 子页模式），页内原返回行随之摘除；
   桌面端顶栏维持站标口径（子页模式只在 ≤768px 生效）。
   账号设置页同款（S-1）：手机端出「‹ 账号安全」返回头，回「我的」
   菜单页（/game/account/menu）。 */
const accountBarBackTo = computed(() =>
  route.name === 'game-account-invite' || route.name === 'game-account-settings'
    ? '/game/account/menu'
    : '',
)

/**
 * 底部坞改走 App.vue 全局常驻（PanelTabbar，≤768px 唯一一套）：
 * 各视图不再自带 <PanelTabbar/>，非 v4 路由（/tg-bind 等）也认同一套，
 * 桌面 ≥769px 由 CSS 隐藏（DESIGN.md v1.1：桌面导航只留顶栏）。
 */

/**
 * 常驻缓存视图（个人中心 PersonalCenterView 等）常驻缓存：切 tab 不再销毁重建，
 * 回来秒出上次的数据，各视图在 onActivated 里做静默刷新（不闪骨架屏）。
 *
 * 缓存 key = 路由 path + 用户 id + 登录会话序列：
 * - 同一 tab 内的实例复用，滚动位置、选项卡状态都保留；
 * - 登出 / 换号 / 重新登录后旧实例不再复用，不会看到上一个登录态的数据；
 * - 未列入 include 的页面（登录等）不受影响，照常每次重建。
 *
 * 2026-10-13：钱包页已删，WalletView 移出缓存；旧页面清理，
 * ProfileView（/profile 已删）→ AccountSettingsView（/game/account）。
 * 2026-11-13：商店整店删除，ShopView 移出缓存。
 * 2026-11-06：/game/account 改为个人中心 PersonalCenterView，缓存对象随之更换；
 * 账号设置（/game/account/settings）是子页，不进缓存（「我的订阅」页已删除）。
 */
// RootView 是根路径分发组件（官网面），一并常驻缓存
// 2026-11-14：片库四页签（首页 StreamHomeView、电影/剧集 LibraryBrowseView、
// 收藏 FavoritesView）加入保活——此前切个页签就销毁重建、全量重拉再看一遍
// 骨架。三视图均显式 defineOptions name 与 include 对齐（不靠文件名推断）；
// 电影/剧集同组件不同 path，viewCacheKey 已含 route.path，各占一份缓存。
// 各视图在 onActivated 里按 5 分钟 TTL 静默刷新（不闪骨架）。
const KEEP_ALIVE_VIEWS = [
  'RootView',
  'PersonalCenterView',
  'StreamHomeView',
  'LibraryBrowseView',
  'FavoritesView',
]
const viewCacheKey = computed(
  () => `${route.path}:${userStore.user?.id ?? 'guest'}#${userStore.sessionSeq}`,
)

const router = useRouter()

let lastTgNotify = 0
function onTgNotBound(e: Event) {
  // 节流：多接口同时 403 时只处理一次
  const now = Date.now()
  if (now - lastTgNotify < 3000) return
  lastTgNotify = now
  const message = (e as CustomEvent)?.detail?.message || '绑定 Telegram 后才能用这个功能，正在带你去绑定'
  warning(message + '，正在前往绑定')
  setTimeout(() => router.push('/game/account'), 600)
}

// ===== 全局 TG 绑定自动弹窗 =====
// 新用户注册后（或任何未绑定用户进入应用时），自动弹出绑定弹窗。
// 这是 LoginView → /tg-bind 页面跳转之外的第二道保险：即使跳转被绕过，
// 用户依然会看到弹窗。已绑定用户永远不会弹。
const showGlobalTgBind = ref(false)
const TG_GUIDE_SHOWN_KEY = 'tg_bind_guide_shown'

async function checkTgBindGuide() {
  // 未登录不查
  if (!userStore.isLoggedIn) return
  // 登录页、/tg-bind 引导页不打扰（2026-10-13：播放页已删）
  if (route.name === 'login' || route.path === '/tg-bind') return
  // 每个标签页会话只自动弹一次，避免刷新反复打扰
  if (sessionStorage.getItem(TG_GUIDE_SHOWN_KEY)) return
  try {
    const st = await tgApi.status()
    // 已绑定、或引导被管理员关闭 → 不弹
    if (st.bound || !st.guide_enabled) return
    sessionStorage.setItem(TG_GUIDE_SHOWN_KEY, '1')
    showGlobalTgBind.value = true
  } catch {
    // 状态拉取失败：静默，不锁死用户
  }
}

function handleGlobalTgBound() {
  // 绑定成功后：标记已展示，下次不再自动弹（st.bound=true 也不会再弹，双保险）
  sessionStorage.setItem(TG_GUIDE_SHOWN_KEY, '1')
}

onMounted(() => {
  window.addEventListener('tg-not-bound', onTgNotBound)
  userStore.init()
  // P0#1：后台重新校验 EA 地址（8001→8002 这类变更 1 小时内自动纠正，不阻塞首屏）
  refreshEmbyBaseUrl()
  // 有登录 token 时后台刷新一次用户信息：购买订阅后 localStorage 里缓存的
  // is_vip 会过期，不刷新则媒体库详情页一直显示"没有生效中的订阅"
  //（2026-09-26 线上实测）。401 时拦截器会自动用 refresh token 续期。
  if (userStore.isLoggedIn) {
    userStore.fetchUser().catch(() => {})
  }
  // TG 绑定引导：延迟 1.5s 等首屏稳定后检查，避免与首屏加载抢资源
  setTimeout(() => { checkTgBindGuide() }, 1500)
})
onUnmounted(() => {
  window.removeEventListener('tg-not-bound', onTgNotBound)
})

// 登录状态变化（注册/登录成功）时检查一次：覆盖 LoginView 跳转被绕过的场景
watch(
  () => userStore.isLoggedIn,
  (loggedIn) => {
    if (loggedIn) {
      setTimeout(() => { checkTgBindGuide() }, 1500)
    } else {
      // 登出后清除标记，下次登录重新评估
      sessionStorage.removeItem(TG_GUIDE_SHOWN_KEY)
      showGlobalTgBind.value = false
    }
  },
)
// 路由切换时也检查一次（比如注册后直接落在首页的场景）
watch(
  () => route.path,
  () => {
    // 延迟到路由稳定后
    setTimeout(() => { checkTgBindGuide() }, 800)
  },
)
</script>

<template>
  <div class="app-shell">
    <AppHeader v-if="showHeader" />
    <AxTopBar v-if="showChrome && isAccountArea" :title="accountBarTitle" :back-to="accountBarBackTo" />
    <RouterView v-slot="{ Component }">
      <!-- max=12：key 按登录会话隔离，登出/换号后旧实例不再命中，攒多了自动淘汰最旧的 -->
      <!-- 嵌套顺序必须是 Transition 在外、KeepAlive 在内（Vue 官方组合形态）：
           反过来 KeepAlive 的直接子级是 Transition，include 只会拿去比
           "Transition" 这个名字，名单永远命不中——此前 RootView /
           PersonalCenterView 名义上保活、实际从未缓存（2026-11-14 亲验：
           首页切走再切回 DOM 探针丢失、整页重挂载重拉）。 -->
      <Transition name="page" mode="out-in">
        <KeepAlive :include="KEEP_ALIVE_VIEWS" :max="12">
          <component :is="Component" :key="viewCacheKey" />
        </KeepAlive>
      </Transition>
    </RouterView>
    <PanelTabbar v-if="showChrome && !isAccountArea && !isStreamArea" />
    <AxAccountDock v-if="showChrome && isAccountArea && !isSubscribePage" />
    <Toast :messages="messages" @remove="remove" />
    <!-- 全局 TG 绑定自动弹窗：新用户注册后自动弹出，已绑定不弹 -->
    <TgBindModal v-model="showGlobalTgBind" @bound="handleGlobalTgBound" />
  </div>
</template>

<style scoped>
.app-shell {
  min-height: 100vh;
  min-height: 100dvh;   /* 移动端地址栏收放时高度不跳 */
  background: var(--au-bg);
}

/* 顶栏是 sticky 的，占文档流；登录页全屏居中、播放页全黑无栏，两者已由 showChrome 排除 */

/* ===== 页面转场（2026-12-04 动效第二批，按学习规格补「每页一层淡淡的动态」）：
   旧页先淡出、新页再淡入浮起（out-in，两段不重叠、不并存占位，无版式
   跳动、无白闪——空档期露出的是 .app-shell 底色，与页面底色同系）。
   数值全走 ax 动效手册既有令牌，不新编：时长 --ax-dur-base（0.2s 通用
   过渡档）、缓动 --ax-ease-standard（通用档）、入场位移 6px 取入场库
   ax-pg-pop 的既有小位移值（走独立 translate 属性，不碰各页根元素
   自身的 transform/入场动画）。旧版只入场 180ms 淡入（冻结的 aurora
   令牌 --au-dur-fast）感知近乎硬切，本批一并收编到 ax 口径。
   克制边界：2026-11-13 重影事故的教训是「整块内容 0.45s 淡入会被读成
   鬼影」，故本转场压在 base 档＋6px 以内、不带 blur、不拉长——只给
   一层淡淡的动态，不做整页大动画。壳层（顶栏/底坞）在 RouterView
   之外不参与；片库底坞 StreamBottomNav 在各页自带的 StreamShell 内
   （存量结构），随页同进同出，本批不动其装配。
   已知边界：经 AxAccountShellGate 透传的 7 个账号页（概览/我的/
   订阅/订阅记录/邀请/团队/安装）入场过渡正常、离场为即时移除
   （页面根元素经插槽透传，Transition 离场侧解析不到可动画元素，
   逐帧实证；闸门改单根渲染函数后入场已通，离场待后续结构单再议，
   见 AxAccountShellGate 文件头）。 ===== */
.page-enter-active {
  transition:
    opacity var(--ax-dur-base) var(--ax-ease-standard),
    translate var(--ax-dur-base) var(--ax-ease-standard);
}
.page-enter-from {
  opacity: 0;
  translate: 0 6px;
}
.page-leave-active {
  transition: opacity var(--ax-dur-base) var(--ax-ease-standard);
}
.page-leave-to {
  opacity: 0;
}
@media (prefers-reduced-motion: reduce) {
  .page-enter-active,
  .page-leave-active {
    transition: none;
  }
}
</style>
