<script setup lang="ts">
/**
 * StreamBottomNav —— 手机版底部导航（批 3，存档末节源码实证）
 * 只在 <768px 出现；悬浮：左右留 12px、底部 = 安全区 + 10px。
 * 两个液态玻璃块（blur 24px、radius 28）：
 * ①主胶囊 4 页签（首页/电影/剧集/收藏），图标 22px 在上、文字在下，
 *   激活 = 文字转强色 + 图标 strokeWidth 2.2（未激活 1.8）+ 背后白 10% 滑块跟随；
 * ②独立搜索块 56×56，点开全屏搜索层（bg/80 + backdrop-blur-xl，仅手机版）；
 *   搜索层空输入时同样有「猜你想看」（与桌面顶栏共用 useGuessRecommendations
 *   的同一份 5 条，点卡进详情）。
 * 页签集合是片库面自己的导航（与全局 PanelTabbar 的五项主导航不是同一套，
 * 片库面路由下 App.vue 不再渲染 PanelTabbar，避免双坞并存）。
 */
import { computed, defineComponent, h, ref } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { Clapperboard, Film, Heart, Search, Tv, X } from 'lucide-vue-next'
import StreamGuessRow from './StreamGuessRow.vue'
import { useGuessRecommendations } from '@/composables/useGuessRecommendations'

const route = useRoute()
const router = useRouter()

/* D2-09：原站首页页签用站标作图标（非房子图形）——这里用 Aetrix 的 A 形标，
   描边风格与 lucide 图标同口径（size/stroke-width 由页签渲染处传）。 */
const AetrixMark = defineComponent({
  props: {
    size: { type: [Number, String], default: 24 },
    strokeWidth: { type: [Number, String], default: 2 },
  },
  setup(props) {
    return () =>
      h(
        'svg',
        {
          width: props.size,
          height: props.size,
          viewBox: '0 0 24 24',
          fill: 'none',
          stroke: 'currentColor',
          'stroke-width': props.strokeWidth,
          'stroke-linecap': 'round',
          'stroke-linejoin': 'round',
          'aria-hidden': 'true',
        },
        [
          h('path', { d: 'M4.5 19.5 12 4l7.5 15.5' }),
          h('path', { d: 'M7.6 14.5h8.8' }),
        ],
      )
  },
})

const TABS = [
  { label: '首页', to: '/library', icon: AetrixMark },
  { label: '电影', to: '/library/movies', icon: Film },
  { label: '剧集', to: '/library/series', icon: Tv },
  { label: '收藏', to: '/favorites', icon: Heart },
] as const

const activeIndex = computed(() => {
  const p = route.path
  if (p === '/library/movies') return 1
  if (p === '/library/series') return 2
  if (p === '/favorites') return 3
  return 0
})

/* 详情/搜索页不属于任何页签时滑块回首页位（与顶栏口径一致） */

/* ---------- 全屏搜索层（仅手机版） ---------- */
const searchOpen = ref(false)
const q = ref('')
const { guessItems, loadGuess } = useGuessRecommendations()
function openSearch() {
  searchOpen.value = true
  void loadGuess()
}
function submitSearch() {
  const term = q.value.trim()
  if (!term) return
  searchOpen.value = false
  void router.push({ path: '/search', query: { q: term } })
}
</script>

<template>
  <nav class="sbn" aria-label="片库导航（手机）">
    <div class="sbn-main">
      <span
        class="sbn-slider"
        :style="{ transform: `translateX(${activeIndex * 100}%)` }"
        aria-hidden="true"
      ></span>
      <RouterLink
        v-for="(tab, i) in TABS"
        :key="tab.to"
        :to="tab.to"
        class="sbn-tab"
        :class="{ 'sbn-tab--on': i === activeIndex }"
        :aria-current="i === activeIndex ? 'page' : undefined"
      >
        <component :is="tab.icon" :size="22" :stroke-width="i === activeIndex ? 2.2 : 1.8" />
        <span class="sbn-tab__label">{{ tab.label }}</span>
      </RouterLink>
    </div>
    <div class="sbn-search-block">
      <button type="button" class="sbn-search-btn" aria-label="搜索" @click="openSearch">
        <Search :size="22" />
      </button>
    </div>

    <!-- 全屏搜索层：仅手机版（桌面走顶栏展开搜索） -->
    <div v-if="searchOpen" class="sbn-overlay">
      <div class="sbn-overlay__bar">
        <Search :size="20" aria-hidden="true" />
        <input
          v-model="q"
          class="sbn-overlay__input"
          type="search"
          placeholder="搜索电影、剧集…"
          aria-label="搜索电影、剧集"
          autofocus
          @keydown.enter.prevent="submitSearch"
        />
        <button type="button" class="sbn-overlay__x" aria-label="关闭搜索" @click="searchOpen = false">
          <X :size="20" />
        </button>
      </div>
      <!-- 空输入：猜你想看（与桌面顶栏同一份 5 条，点卡进详情并收层） -->
      <div v-if="!q.trim() && guessItems.length" class="sbn-overlay__guess">
        <StreamGuessRow :items="guessItems" @select="searchOpen = false" />
      </div>
      <p class="sbn-overlay__hint">输入片名后按回车查看全部结果</p>
      <p class="sbn-overlay__brand"><Clapperboard :size="16" aria-hidden="true" /> 片库搜索</p>
    </div>
  </nav>
</template>

<style scoped>
/* 容器：fixed、左右 12px、底部安全区 + 10px；桌面（≥768px）不渲染 */
.sbn {
  display: none;
}
@media (max-width: 767px) {
  .sbn {
    display: flex;
    align-items: flex-end;
    gap: 10px; /* 两块之间 gap-2.5 ≈ 10px */
    position: fixed;
    left: 12px;
    right: 12px;
    bottom: calc(env(safe-area-inset-bottom) + 10px);
    z-index: 65;
  }
}
/* 液态玻璃块：radius 28、blur 24px + saturate 160%；
   玻璃配方六件齐：半透底（--ax-s-glass）＋亮边（--ax-s-glass-border）
   ＋内高光/大柔影（--ax-s-navdock-shadow 内的 inset 与外影）。
   2026-11-14 用户亲点「玻璃程度不够」后按友站观感调透，此前底 alpha
   0.72/0.66 近实色、边是暗边、无内高光，看着是磨砂塑料板不是玻璃。 */
.sbn-main,
.sbn-search-block {
  border-radius: 28px;
  background: var(--ax-s-glass);
  border: 1px solid var(--ax-s-glass-border);
  backdrop-filter: blur(24px) saturate(160%);
  -webkit-backdrop-filter: blur(24px) saturate(160%);
  box-shadow: var(--ax-s-navdock-shadow);
}
.sbn-main {
  position: relative;
  flex: 1;
  display: flex;
  padding: 4px; /* 内 p-1 */
}
/* 激活滑块：宽 25%、滑动跟随；选中片与坞身同材质、只差一档
   （深色＝提亮玻璃，浅色＝浅灰玻璃，均配 --ax-s-slider-shadow 内高光），
   不再用平板实色（原浅色 rgba(17,17,17,0.08) 平灰、深色白 0.10） */
.sbn-slider {
  position: absolute;
  top: 4px;
  bottom: 4px;
  left: 4px;
  width: calc((100% - 8px) / 4);
  border-radius: 24px;
  background: var(--ax-s-slider-bg);
  box-shadow: var(--ax-s-slider-shadow);
  transition: transform 0.28s var(--ax-ease-pop);
}
.sbn-tab {
  position: relative;
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 2px; /* gap-0.5 */
  padding: 6px 0; /* py-1.5 */
  color: var(--ax-s-text-2);
  text-decoration: none;
  font-size: 11px;
  font-weight: var(--ax-fw-medium);
  /* 按压微反馈（2026-12-04 学习规格）：全站按压令牌 0.97 / micro
     0.15s；用独立 scale 属性，不干扰滑块 transform */
  transition: scale var(--ax-press-dur) var(--ax-ease-spring);
}
.sbn-tab:active {
  scale: var(--ax-press-scale);
}
.sbn-tab--on {
  color: var(--ax-s-text);
}
.sbn-search-block {
  flex: none;
  display: flex;
  align-items: center;
  justify-content: center;
  /* 块体 = 56×56 按钮 + 1px 边框一圈 = 58×58，不被容器拉伸 */
  width: 58px;
  height: 58px;
}
.sbn-search-btn {
  width: 56px;
  height: 56px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border: none;
  border-radius: 28px;
  background: transparent;
  color: var(--ax-s-text);
  cursor: pointer;
  /* 按压微反馈（2026-12-04 学习规格）：同 .sbn-tab 口径 */
  transition: scale var(--ax-press-dur) var(--ax-ease-spring);
}
.sbn-search-btn:active {
  scale: var(--ax-press-scale);
}
/* 全屏搜索层：bg-canvas/80 + backdrop-blur-xl */
.sbn-overlay {
  position: fixed;
  inset: 0;
  z-index: 70;
  padding: calc(env(safe-area-inset-top) + 18px) 16px 16px;
  background: color-mix(in srgb, var(--ax-s-bg) 80%, transparent);
  backdrop-filter: blur(24px);
  -webkit-backdrop-filter: blur(24px);
}
.sbn-overlay__bar {
  display: flex;
  align-items: center;
  gap: 10px;
  height: 52px;
  padding: 0 8px 0 16px;
  border-radius: 26px;
  background: var(--ax-s-pill-bg);
  border: 1px solid var(--ax-s-pill-border);
  color: var(--ax-s-text);
}
.sbn-overlay__input {
  flex: 1;
  min-width: 0;
  border: none;
  outline: none;
  background: transparent;
  color: var(--ax-s-text);
  font: inherit;
  font-size: 16px;
}
.sbn-overlay__x {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  border: none;
  border-radius: 50%;
  background: transparent;
  color: var(--ax-s-text);
  cursor: pointer;
}
.sbn-overlay__guess {
  margin-top: 20px;
}
.sbn-overlay__hint {
  margin: 16px 4px 0;
  font-size: 13px;
  color: var(--ax-s-text-2);
}
.sbn-overlay__brand {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 28px 4px 0;
  font-size: 13px;
  color: var(--ax-s-text-2);
}
@media (prefers-reduced-motion: reduce) {
  .sbn-slider {
    transition: none;
  }
}
</style>
