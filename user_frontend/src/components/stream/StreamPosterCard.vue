<script setup lang="ts">
/**
 * StreamPosterCard —— 片库海报卡（批 3）
 * 实测口径（存档第 4 节）：海报 2:3、圆角 12–14；标题 17–18px 粗；
 * 元信息 14px 灰、评分黑色粗体。首页海报无任何角标、悬停无浮层——
 * 本组件不渲染角标、不做悬停浮层（收藏星钮是收藏页的业务控件，
 * 由收藏页自己叠加，不在本组件内）。
 * 批 B 微交互（2026-11-14）：悬停只给「反馈」不给「浮层」——海报图
 * 轻缩放＋海报框影深（数值走 ax 动效手册）；图片加载完成淡入，
 * 不再整块硬切出现。
 */
import { computed, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import { Clapperboard } from 'lucide-vue-next'
import { blurHashDataUrl } from '@/utils/blurhash'

const props = withDefaults(
  defineProps<{
    title: string
    /** 元信息左段（年份 · 类型…），评分单独走 rating 以便粗体 */
    meta?: string
    rating?: number | null
    image?: string
    /** BlurHash 占位：真图加载完成前渲染模糊图，不留空白块 */
    blurHash?: string | null
    to: string
    /** 横滑行大卡 260 宽 / 网格卡 228 宽，两档共用同一模具 */
    size?: 'row' | 'grid'
  }>(),
  { meta: '', rating: null, image: '', blurHash: null, size: 'row' },
)

/** 占位图 data URL（解码结果在 utils 层按哈希缓存） */
const placeholder = computed(() => blurHashDataUrl(props.blurHash))

/** 图片加载失败（个别条目图 404 等）：撤下 img 换占位，不留浏览器裂图图标 */
const broken = ref(false)
/** 图片加载完成标记：未完成时 opacity 0，完成后淡入（批 B） */
const loaded = ref(false)
watch(
  () => props.image,
  () => {
    broken.value = false
    loaded.value = false
  },
)
</script>

<template>
  <RouterLink class="sp-card" :class="`sp-card--${size}`" :to="to">
    <span class="sp-poster">
      <img v-if="placeholder && image && !broken && !loaded" :src="placeholder" alt="" aria-hidden="true" class="sp-blur" />
      <img v-if="image && !broken" :src="image" alt="" loading="lazy" decoding="async" class="sp-img" :class="{ 'sp-img--loaded': loaded }" @load="loaded = true" @error="broken = true" />
      <Clapperboard v-else :size="30" :stroke-width="1.5" class="sp-fallback" aria-hidden="true" />
    </span>
    <span class="sp-title" :title="title">{{ title }}</span>
    <span class="sp-meta">
      <span v-if="meta" class="sp-meta__text">{{ meta }}</span>
      <b v-if="rating" class="sp-rating">{{ meta ? ' · ' : '' }}{{ rating.toFixed(1) }}</b>
    </span>
  </RouterLink>
</template>

<style scoped>
.sp-card {
  display: block;
  text-decoration: none;
  color: var(--ax-s-text);
  min-width: 0;
  /* 按压微反馈（2026-12-04 动效第二批）：走全站按压令牌（0.97 /
     micro 0.15s / spring），用独立 scale 属性，不与海报图的悬停
     缩放 transform 及加载淡入冲突；:active 按下即生效，跳转前可见 */
  transition: scale var(--ax-press-dur) var(--ax-ease-spring);
}
.sp-card:active {
  scale: var(--ax-press-scale);
}
@media (prefers-reduced-motion: reduce) {
  .sp-card {
    transition: none;
  }
}
.sp-card--row {
  flex: 0 0 260px;
  width: 260px;
}
.sp-card--grid {
  width: 100%;
}
.sp-poster {
  position: relative;
  display: flex;
  align-items: center;
  justify-content: center;
  aspect-ratio: 2 / 3;
  border-radius: 16px; /* 质感第二波（2026-11-18）：友站实测约 16，原 13 偏小 */
  overflow: hidden;
  background: var(--ax-s-card-soft);
  transition: box-shadow var(--ax-dur-base) var(--ax-ease-standard);
}
/* BlurHash 占位：铺满海报框，真图淡入后由 loaded 切换撤下 */
.sp-blur {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
}
.sp-img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  /* 加载淡入（批 B）：完成前透明，完成后按 layout 档淡入；
     transform 同档供悬停轻缩放共用一条过渡 */
  opacity: 0;
  transition:
    opacity var(--ax-dur-layout) var(--ax-ease-standard),
    transform var(--ax-dur-layout) var(--ax-ease-standard);
}
.sp-img--loaded {
  opacity: 1;
}
/* 悬停反馈（批 B）：只在真有悬停能力的设备上——海报轻缩放＋框影加深，
   不加浮层（守本组件实测口径） */
@media (hover: hover) {
  .sp-card:hover .sp-poster {
    box-shadow: var(--ax-s-shadow-pill);
  }
  .sp-card:hover .sp-img {
    transform: scale(1.04);
  }
}
.sp-fallback {
  color: var(--ax-s-text-2);
}
.sp-title {
  display: block;
  margin-top: 14px;
  font-size: 17px;
  font-weight: var(--ax-fw-bold);
  line-height: 1.3;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.sp-meta {
  display: flex;
  align-items: baseline;
  margin-top: 4px;
  font-size: 14px;
  color: var(--ax-s-text-2);
  white-space: nowrap;
  overflow: hidden;
}
/* 左段（年份·类型·时长）可截断，评分段永不截断——窄卡上评分必须在场（友站手机卡口径） */
.sp-meta__text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}
.sp-rating {
  flex: none;
}
.sp-rating {
  color: var(--ax-s-text);
  font-weight: var(--ax-fw-bold);
}
@media (max-width: 767px) {
  .sp-card--row {
    /* 录屏实证：手机横滑约 2.2 张露头（390 宽、左右 20、间距 14 → 卡宽约 152） */
    flex-basis: 152px;
    width: 152px;
  }
  .sp-title {
    font-size: 14px;
    margin-top: 10px;
  }
  .sp-meta {
    font-size: 12px;
  }
}
</style>
