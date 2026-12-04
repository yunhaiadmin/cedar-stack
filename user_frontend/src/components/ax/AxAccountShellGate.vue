<script lang="ts">
/**
 * AxAccountShellGate —— 桌面并壳闸门（2026-11-14 桌面用户中心统一壳单）
 *
 * 背景：概览/订阅服务/订阅记录/邀请/团队/安装原本是手机形态的整页
 * （自带 100dvh 底色与返回顶栏），桌面宽屏上无侧栏壳，点进去像换了
 * 一个后台、还回不去。本闸门只负责一件事：
 * - ≥769px（桌面，与 AxAccountLayout 侧栏显隐同断点）：把页面内容
 *   装进 AxAccountLayout，用户中心全域同壳同侧栏；
 * - ≤768px（手机）：原样透传，页面保持现行 app 形态一字不动
 *   （底坞＋单列＋吸底条等都不受影响）。
 *
 * 用法：页面根模板包一层即可，页面自身不感知壳的存在：
 *   <AxAccountShellGate><div class="xx-page">…</div></AxAccountShellGate>
 * 壳内贴合（扣高度、隐藏壳内冗余的移动返回顶栏、结算条让开侧栏）
 * 由 AxAccountLayout 的全局样式按页根类名统一处理。
 *
 * 实现形态（2026-12-04 动效第二批改）：本组件必须以「单根 vnode」
 * 落地——模板写法（v-if 布局壳 / v-else 裸插槽、动态 component 透传）
 * 都会让组件根成为 fragment 或动态组件占位，App.vue 的页面过渡
 * （Transition）解析不到真实根元素，闸门页切换永远硬切（已逐帧
 * 实证）。故改用渲染函数直出：桌面回 AxAccountLayout vnode、手机
 * 回插槽的第一个根 vnode，两分支都是单根，渲染产物与原模板逐字
 * 一致（不新增任何 DOM 节点）。
 * 已知边界（同批逐帧实证）：闸门页的「入场」过渡经此形态可正常
 * 挂载（opacity/translate 逐帧可测）；「离场」仍为即时移除——页面
 * 根元素经插槽透传后，Vue 的 Transition 在离场侧解析不到可动画
 * 的元素（多组对照实证：布局壳页离场正常、闸门页入场正常、唯
 * 闸门页离场无类）。彻底修需闸门自持真实根元素包裹页面，与本
 * 闸门「手机端原样透传」的契约冲突，不在本批动。
 */
import { defineComponent, h, onBeforeUnmount, onMounted, ref } from 'vue'
import AxAccountLayout from './AxAccountLayout.vue'

const DESKTOP_QUERY = '(min-width: 769px)'

export default defineComponent({
  name: 'AxAccountShellGate',
  setup(_, { slots }) {
    const isDesktop = ref(
      typeof window !== 'undefined' && typeof window.matchMedia === 'function'
        ? window.matchMedia(DESKTOP_QUERY).matches
        : true,
    )

    let mql: MediaQueryList | null = null
    function onChange(e: MediaQueryListEvent) {
      isDesktop.value = e.matches
    }

    onMounted(() => {
      mql = window.matchMedia(DESKTOP_QUERY)
      isDesktop.value = mql.matches
      mql.addEventListener('change', onChange)
    })
    onBeforeUnmount(() => {
      mql?.removeEventListener('change', onChange)
    })

    return () => {
      if (isDesktop.value) {
        return h(AxAccountLayout, null, slots)
      }
      /* 各页在闸门内只放一个根元素（已逐页核对），取第一个根 vnode
         直出，保持单根；渲染产物与原 <slot/> 透传一致 */
      return slots.default?.()[0]
    }
  },
})
</script>
