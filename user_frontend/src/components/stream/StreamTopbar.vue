<script setup lang="ts">
/**
 * StreamTopbar —— 片库面双胶囊顶栏（批 3，说明书 2.1 片库面变体）
 * 实测数值（参考站逆向存档 第 1/9 节）：
 * 左胶囊高 46/圆角 23 毛玻璃，内含标志 + 首页/电影/剧集/收藏，
 * 激活项为内嵌胶囊高 34/圆角 17；右胶囊高 46，含搜索/外观/头像 28。
 * 媒体库设置入口（学习规格）：settingsEntry 为真时（仅片库首页由
 * StreamShell 传入）右胶囊在外观钮前多一颗同尺寸齿轮钮，进设置页。
 * 搜索：点放大镜向左展开宽约 560、高 46 的搜索条；下拉面板 480×490、
 * 圆角 20、结果行高 72（缩略图 40×60）。数据走现行 Emby 协议搜索口，
 * 与搜索结果页同一口径，不新造接口。
 * 空输入时面板换「猜你想看」（友站口径 5 条）：信号全部取现行只读口——
 * 门户续看（在播优先，与片库首页同一口）→ 协议口 Latest（最近添加）→
 * 协议口 Items 按 CommunityRating 降序（高分补齐），按序去重取满 5 条；
 * 某一路拉不到就用其余路补，不新建行为追踪、不造假数据。
 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { Clapperboard, MonitorSmartphone, Moon, Search, Settings, Sun, X } from 'lucide-vue-next'
import BrandMark from '@/components/BrandMark.vue'
import { embyApi as embyProtocol, imageUrl, type EmbyItem } from '@/api/emby'
import StreamGuessRow from './StreamGuessRow.vue'
import { useGuessRecommendations } from '@/composables/useGuessRecommendations'
import { useUserStore } from '@/stores/user'
import { branding } from '@/composables/useBranding'

const props = withDefaults(
  defineProps<{
    pref: 'system' | 'light' | 'dark'
    resolved: 'light' | 'dark'
    /** 媒体库设置入口（齿轮钮，与工具胶囊内其余钮同尺寸）：仅片库首页传 true */
    settingsEntry?: boolean
  }>(),
  { settingsEntry: false },
)
const emit = defineEmits<{ 'cycle-theme': [] }>()

const route = useRoute()
const router = useRouter()
const userStore = useUserStore()

const NAV = [
  { label: '首页', to: '/library' },
  { label: '电影', to: '/library/movies' },
  { label: '剧集', to: '/library/series' },
  { label: '收藏', to: '/favorites' },
] as const

function isActive(to: string): boolean {
  if (to === '/library') return route.path === '/library'
  return route.path === to || route.path.startsWith(`${to}/`)
}

const themeIcon = computed(() =>
  props.pref === 'light' ? Sun : props.pref === 'dark' ? Moon : MonitorSmartphone,
)
const themeLabel = computed(
  () => `外观：${props.pref === 'system' ? '跟随系统' : props.pref === 'light' ? '浅色' : '深色'}（点击切换）`,
)

const avatarText = computed(() => {
  const raw = userStore.user?.username || '用'
  return raw.charAt(0).toUpperCase()
})

/* ---------- 展开式搜索 + 下拉面板 ---------- */
const searchOpen = ref(false)
const query = ref('')
const results = ref<EmbyItem[]>([])
const searching = ref(false)
let debounce = 0
let seq = 0

function openSearch() {
  searchOpen.value = true
  void loadGuess()
}
function closeSearch() {
  searchOpen.value = false
  query.value = ''
  results.value = []
}

watch(query, (q) => {
  window.clearTimeout(debounce)
  const term = q.trim()
  if (!term) {
    results.value = []
    searching.value = false
    return
  }
  searching.value = true
  debounce = window.setTimeout(() => {
    void runSearch(term)
  }, 280)
})

async function runSearch(term: string) {
  const my = ++seq
  try {
    const res = await embyProtocol.getItems({
      searchTerm: term,
      includeTypes: ['Movie', 'Series'],
      limit: 12,
      recursive: true,
    })
    if (my !== seq) return
    results.value = res.Items || []
  } catch {
    if (my === seq) results.value = []
  } finally {
    if (my === seq) searching.value = false
  }
}

/* ---------- 猜你想看（空输入浮层）：数据/排序在 composable，与手机层共用 ---------- */
const { guessItems, loadGuess } = useGuessRecommendations()

function goResults() {
  const term = query.value.trim()
  if (!term) return
  closeSearch()
  void router.push({ path: '/search', query: { q: term } })
}

function thumb(item: EmbyItem): string {
  return item.ImageTags?.Primary ? imageUrl(item.Id, 'Primary', 80) : ''
}
/** 下拉拇指失败兜底（FE-23，与海报卡 broken 口径一致）：失败记条目 id，
    模板改走已有的 Clapperboard 占位，不出破图 */
const brokenThumbs = ref<ReadonlySet<string>>(new Set())
function onThumbError(id: string) {
  brokenThumbs.value = new Set(brokenThumbs.value).add(id)
}
function metaLine(item: EmbyItem): string {
  const parts: string[] = []
  if (item.ProductionYear) parts.push(String(item.ProductionYear))
  if (item.Genres?.length) parts.push(item.Genres.slice(0, 2).join(' / '))
  if (item.CommunityRating) parts.push(`★ ${item.CommunityRating.toFixed(1)}`)
  return parts.join(' · ')
}
/** 命中词高亮：把标题按关键词切段（渲染用，非 HTML 注入） */
function segments(name: string): Array<{ text: string; hit: boolean }> {
  const term = query.value.trim()
  if (!term) return [{ text: name, hit: false }]
  const idx = name.toLowerCase().indexOf(term.toLowerCase())
  if (idx < 0) return [{ text: name, hit: false }]
  return [
    { text: name.slice(0, idx), hit: false },
    { text: name.slice(idx, idx + term.length), hit: true },
    { text: name.slice(idx + term.length), hit: false },
  ].filter((s) => s.text)
}

function onKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && searchOpen.value) closeSearch()
}
document.addEventListener('keydown', onKeydown)
onBeforeUnmount(() => document.removeEventListener('keydown', onKeydown))
</script>

<template>
  <header class="stream-topbar">
    <nav class="st-capsule st-capsule--nav" aria-label="片库导航">
      <RouterLink to="/library" class="st-logo" :aria-label="branding.site_name">
        <span class="st-logo__mark"><BrandMark /></span>
      </RouterLink>
      <RouterLink
        v-for="item in NAV"
        :key="item.to"
        :to="item.to"
        class="st-nav-item"
        :class="{ 'st-nav-item--on': isActive(item.to) }"
        :aria-current="isActive(item.to) ? 'page' : undefined"
      >{{ item.label }}</RouterLink>
    </nav>

    <div class="st-right">
      <!-- 展开搜索条（桌面）：宽约 560、高 46 -->
      <div v-if="searchOpen" class="st-searchbar">
        <Search :size="18" class="st-searchbar__icon" aria-hidden="true" />
        <input
          v-model="query"
          class="st-searchbar__input"
          type="search"
          placeholder="搜索电影、剧集…"
          aria-label="搜索电影、剧集"
          autofocus
          @keydown.enter.prevent="goResults"
        />
        <button type="button" class="st-searchbar__x" aria-label="关闭搜索" @click="closeSearch">
          <X :size="16" />
        </button>
        <!-- 下拉面板：480×490、圆角 20、结果行 72 -->
        <div v-if="query.trim()" class="st-panel" role="listbox" aria-label="搜索建议">
          <button type="button" class="st-panel__more" @click="goResults">查看更多相关结果 →</button>
          <p class="st-panel__count">{{ searching ? '正在搜索…' : `前 ${results.length} 条相关结果` }}</p>
          <div class="st-panel__list">
            <RouterLink
              v-for="item in results"
              :key="item.Id"
              class="st-panel__row"
              :to="{ name: 'media-detail', params: { id: item.Id } }"
              @click="closeSearch"
            >
              <span class="st-panel__thumb">
                <img v-if="thumb(item) && !brokenThumbs.has(item.Id)" :src="thumb(item)" alt="" loading="lazy" @error="onThumbError(item.Id)" />
                <Clapperboard v-else :size="16" aria-hidden="true" />
              </span>
              <span class="st-panel__body">
                <span class="st-panel__title">
                  <template v-for="(seg, i) in segments(item.Name)" :key="i"><mark v-if="seg.hit" class="st-hit">{{ seg.text }}</mark><template v-else>{{ seg.text }}</template></template>
                </span>
                <span class="st-panel__meta">{{ metaLine(item) }}</span>
              </span>
              <span class="st-panel__type">{{ item.Type === 'Series' ? '剧集' : '电影' }}</span>
            </RouterLink>
            <p v-if="!searching && results.length === 0" class="st-panel__empty">没有找到相关结果</p>
          </div>
        </div>
        <!-- 空输入：猜你想看（海报卡横排，点卡进详情） -->
        <div v-if="!query.trim() && guessItems.length" class="st-panel st-panel--guess">
          <StreamGuessRow :items="guessItems" @select="closeSearch" />
        </div>
      </div>

      <div class="st-capsule st-capsule--tools">
        <button
          v-if="!searchOpen"
          type="button"
          class="st-tool"
          aria-label="搜索"
          @click="openSearch"
        >
          <Search :size="18" />
        </button>
        <RouterLink
          v-if="settingsEntry"
          :to="{ name: 'library-settings' }"
          class="st-tool"
          aria-label="媒体库设置"
        >
          <Settings :size="18" />
        </RouterLink>
        <button
          type="button"
          class="st-tool"
          :title="themeLabel"
          :aria-label="themeLabel"
          @click="emit('cycle-theme')"
        >
          <component :is="themeIcon" :size="18" />
        </button>
        <RouterLink to="/game/account" class="st-avatar" :aria-label="'我的'">{{ avatarText }}</RouterLink>
      </div>
    </div>
  </header>
</template>

<style scoped>
.stream-topbar {
  position: sticky;
  top: 0;
  z-index: 60;
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding: 14px clamp(16px, 5vw, 96px) 0;
  pointer-events: none;
}
.stream-topbar > * {
  pointer-events: auto;
}
/* 双胶囊：高 46、圆角 23、毛玻璃 + 柔光阴影 + 细边框
   质感第二波（2026-11-18）：由 12px 单层柔影升 slab 档（blur 24px saturate 160%＋阴影束），
   与友站顶栏透色强度对齐；底/边/选中白胶囊形态沿用 --ax-s-* 片库面令牌，不动。 */
.st-capsule {
  display: flex;
  align-items: center;
  height: 46px;
  border-radius: 23px;
  background: var(--ax-s-pill-bg);
  border: 1px solid var(--ax-s-pill-border);
  box-shadow: var(--ax-glass-slab-shadow);
  backdrop-filter: var(--ax-glass-slab-filter);
  -webkit-backdrop-filter: var(--ax-glass-slab-filter);
}
.st-capsule--nav {
  gap: 2px;
  padding: 0 6px 0 10px;
}
.st-logo {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  color: var(--ax-s-text);
  text-decoration: none;
  flex: none;
}
.st-logo__mark {
  width: 21px;
  height: 20px;
  flex: none;
}
.st-nav-item {
  display: inline-flex;
  align-items: center;
  height: 34px;
  padding: 0 19px;
  border-radius: 17px;
  font-size: 15px;
  font-weight: var(--ax-fw-medium);
  color: var(--ax-s-text-2);
  text-decoration: none;
  white-space: nowrap;
}
.st-nav-item--on {
  background: var(--ax-s-pill-active-bg);
  color: var(--ax-s-pill-active-text);
  font-weight: var(--ax-fw-semibold);
  box-shadow: var(--ax-shadow-seg);
}
.st-right {
  display: flex;
  align-items: flex-start;
  gap: 10px;
}
.st-capsule--tools {
  gap: 2px;
  padding: 0 8px;
  flex: none;
}
.st-tool {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 38px;
  height: 38px;
  border: none;
  border-radius: 50%;
  background: transparent;
  color: var(--ax-s-text);
  cursor: pointer;
}
/* 设置入口是 RouterLink（<a>），去掉锚点默认下划线，形态与同胶囊钮一致 */
a.st-tool {
  text-decoration: none;
}
.st-avatar {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  margin-left: 4px;
  border-radius: 50%;
  background: var(--ax-s-text);
  color: var(--ax-s-bg);
  font-size: 13px;
  font-weight: var(--ax-fw-bold);
  text-decoration: none;
  flex: none;
  align-self: center;
}
/* 展开搜索条：宽约 560、高 46（窄屏下占满可用宽度） */
.st-searchbar {
  position: relative;
  display: flex;
  align-items: center;
  gap: 8px;
  width: min(560px, calc(100vw - 220px));
  height: 46px;
  padding: 0 8px 0 16px;
  border-radius: 23px;
  background: var(--ax-s-pill-bg);
  border: 1px solid var(--ax-s-pill-border);
  box-shadow: var(--ax-s-shadow-pill);
  backdrop-filter: blur(12px) saturate(160%);
  -webkit-backdrop-filter: blur(12px) saturate(160%);
}
.st-searchbar__icon {
  color: var(--ax-s-text-2);
  flex: none;
}
.st-searchbar__input {
  flex: 1;
  min-width: 0;
  border: none;
  outline: none;
  background: transparent;
  color: var(--ax-s-text);
  font: inherit;
  font-size: 15px;
}
.st-searchbar__input::placeholder {
  color: var(--ax-s-text-2);
}
.st-searchbar__x {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  border: none;
  border-radius: 50%;
  background: transparent;
  color: var(--ax-s-text-2);
  cursor: pointer;
  flex: none;
}
/* 下拉面板：宽 480、高约 490、圆角 20 */
.st-panel {
  position: absolute;
  top: calc(100% + 10px);
  right: 0;
  width: min(480px, calc(100vw - 32px));
  max-height: 490px;
  overflow: hidden auto;
  border-radius: 20px;
  background: var(--ax-s-panel-bg);
  border: 1px solid var(--ax-s-border);
  box-shadow: var(--ax-shadow-modal);
  padding: 10px;
  z-index: 70;
}
.st-panel__more {
  display: block;
  width: 100%;
  padding: 8px 10px;
  border: none;
  background: transparent;
  color: var(--ax-s-text);
  font-size: 14px;
  font-weight: var(--ax-fw-semibold);
  text-align: left;
  cursor: pointer;
}
.st-panel__count {
  margin: 0;
  padding: 0 10px 6px;
  font-size: 13px;
  color: var(--ax-s-text-2);
}
.st-panel__row {
  display: flex;
  align-items: center;
  gap: 12px;
  height: 72px;
  padding: 0 10px;
  border-radius: 12px;
  text-decoration: none;
  color: var(--ax-s-text);
}
.st-panel__row:hover {
  background: var(--ax-s-highlight);
}
.st-panel__thumb {
  flex: none;
  width: 40px;
  height: 60px;
  border-radius: 6px;
  overflow: hidden;
  background: var(--ax-s-card-soft);
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--ax-s-text-2);
}
.st-panel__thumb img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}
.st-panel__body {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.st-panel__title {
  font-size: 15px;
  font-weight: var(--ax-fw-semibold);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.st-hit {
  background: var(--ax-s-highlight);
  color: inherit;
  border-radius: 3px;
  padding: 0 1px;
}
.st-panel__meta {
  font-size: 13px;
  color: var(--ax-s-text-2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.st-panel__type {
  flex: none;
  padding: 2px 8px;
  border: 1px solid var(--ax-s-border);
  border-radius: 10px;
  font-size: 12px;
  color: var(--ax-s-text-2);
}
.st-panel__empty {
  margin: 0;
  padding: 18px 10px;
  font-size: 14px;
  color: var(--ax-s-text-2);
  text-align: center;
}
/* 猜你想看面板：只留面板内边距，卡片样式在 StreamGuessRow 内 */
.st-panel--guess {
  padding: 12px 10px;
}
@media (max-width: 767px) {
  .stream-topbar {
    padding: 10px 12px 0;
  }
  /* 手机：左胶囊只留标志 + 当前四项压缩（底部玻璃导航承担主导航，顶栏不重复占位） */
  .st-nav-item {
    padding: 0 10px;
    font-size: 14px;
  }
  .st-searchbar {
    width: calc(100vw - 24px);
    position: absolute;
    left: 12px;
    right: 12px;
    top: 10px;
  }
}
</style>
