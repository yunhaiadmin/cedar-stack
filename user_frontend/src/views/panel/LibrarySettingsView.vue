<script setup lang="ts">
/**
 * 媒体库设置（/library/settings，学习规格）
 * 两区块：①默认主题——主题逐行，选中态为大圆角卡（粗竖条＋粗标题）、
 * 未选态为裸行（细竖线＋常规字重），点卡即切换并保存，下方集合清单
 * 随主题换；②集合——当前主题的集合逐行（显隐开关＋上移/下移），
 * 每次变更即保存。数据走 /api/user/media-library/settings
 * （GET 读整包、PUT 存整包并回最新完整结果，以回包为准回填）。
 * 保存失败：回滚到上次已确认状态并弹错提示，不静默吞。
 * 数值全走站内既有令牌：圆角 --ax-radius-card、时长/缓动
 * --ax-dur-* / --ax-ease-*、按压 --ax-press-*、开关与全站同模
 * （44×24 轨道＋20px 钮、52×44 命中区，配色换片库面 --ax-s-* 等价位）。
 */
import { computed, onMounted, ref } from 'vue'
import { ChevronDown, ChevronUp } from 'lucide-vue-next'
import StreamShell from '@/components/stream/StreamShell.vue'
import { useToast } from '@/composables/useToast'
import {
  embyApi,
  type LibrarySettings,
  type LibrarySettingsSection,
} from '@/api'

defineOptions({ name: 'LibrarySettingsView' })

const toast = useToast()

const loading = ref(true)
const loadError = ref('')
const saving = ref(false)

/** 当前展示状态（sections 已按 sort 升序排好） */
const settings = ref<LibrarySettings | null>(null)
/** 上次已确认状态（GET 或最近一次 PUT 回包）：保存失败时回滚到这里 */
const confirmed = ref<LibrarySettings | null>(null)

const themes = computed(() => settings.value?.themes ?? [])
const sections = computed(() => settings.value?.sections ?? [])
const defaultTheme = computed(() => settings.value?.default_theme ?? '')

function errText(err: unknown): string {
  const msg = (err as { userMessage?: string })?.userMessage
  if (msg) return msg
  if (err instanceof Error) return err.message
  return '加载失败'
}

function adopt(data: LibrarySettings) {
  const sorted = [...data.sections].sort((a, b) => a.sort - b.sort)
  settings.value = { ...data, sections: sorted }
  confirmed.value = JSON.parse(JSON.stringify(settings.value)) as LibrarySettings
}

async function load() {
  loading.value = true
  loadError.value = ''
  try {
    adopt(await embyApi.getLibrarySettings())
  } catch (err) {
    loadError.value = errText(err)
  } finally {
    loading.value = false
  }
}

onMounted(() => {
  void load()
})

/** 保存整包：乐观更新已在调用方落到 settings，这里负责发请求、
    成功以回包为准回填、失败回滚到 confirmed 并给可见提示 */
async function persist() {
  if (!settings.value || saving.value) return
  saving.value = true
  const payload = {
    default_theme: settings.value.default_theme,
    sections: settings.value.sections.map((s, i) => ({
      key: s.key,
      visible: s.visible,
      sort: i,
    })),
  }
  try {
    adopt(await embyApi.updateLibrarySettings(payload))
  } catch {
    if (confirmed.value) {
      settings.value = JSON.parse(JSON.stringify(confirmed.value)) as LibrarySettings
    }
    toast.error('保存失败，已恢复之前的设置')
  } finally {
    saving.value = false
  }
}

function pickTheme(key: string) {
  if (!settings.value || saving.value || key === defaultTheme.value) return
  settings.value = { ...settings.value, default_theme: key }
  void persist()
}

function toggleSection(section: LibrarySettingsSection) {
  if (!settings.value || saving.value) return
  settings.value = {
    ...settings.value,
    sections: settings.value.sections.map((s) =>
      s.key === section.key ? { ...s, visible: !s.visible } : s,
    ),
  }
  void persist()
}

function moveSection(section: LibrarySettingsSection, dir: -1 | 1) {
  if (!settings.value || saving.value) return
  const list = [...settings.value.sections]
  const idx = list.findIndex((s) => s.key === section.key)
  const next = idx + dir
  if (idx < 0 || next < 0 || next >= list.length) return
  ;[list[idx], list[next]] = [list[next], list[idx]]
  settings.value = { ...settings.value, sections: list }
  void persist()
}
</script>

<template>
  <StreamShell>
    <div class="ls-wrap">
      <h1 class="ls-h1">媒体库设置</h1>

      <div v-if="loadError" class="ls-error" role="alert">
        设置没加载出来：{{ loadError }}<br />
        <button type="button" class="ls-retry" :disabled="loading" @click="load">
          {{ loading ? '正在重试…' : '重试' }}
        </button>
      </div>

      <!-- 加载中不渲染占位（骨架已删，站内口径）：只留页面底色与标题 -->
      <template v-else-if="settings">
        <!-- 默认主题 -->
        <section class="ls-group">
          <h2 class="ls-gtitle">默认主题</h2>
          <div v-if="themes.length" class="ls-themes" role="radiogroup" aria-label="默认主题">
            <button
              v-for="theme in themes"
              :key="theme.key"
              type="button"
              class="ls-theme"
              :class="{ 'ls-theme--on': theme.key === defaultTheme }"
              role="radio"
              :aria-checked="theme.key === defaultTheme"
              :disabled="saving"
              @click="pickTheme(theme.key)"
            >
              <span class="ls-theme__bar" aria-hidden="true"></span>
              <span class="ls-theme__title">{{ theme.title }}</span>
            </button>
          </div>
          <p v-else class="ls-empty">暂无可设置的主题</p>
        </section>

        <!-- 集合 -->
        <section class="ls-group">
          <h2 class="ls-gtitle">集合</h2>
          <div v-if="sections.length" class="ls-sections">
            <div v-for="(section, idx) in sections" :key="section.key" class="ls-row">
              <span class="ls-row__title">{{ section.title }}</span>
              <span class="ls-row__moves">
                <button
                  type="button"
                  class="ls-move"
                  :disabled="saving || idx === 0"
                  :aria-label="`上移 ${section.title}`"
                  @click="moveSection(section, -1)"
                >
                  <ChevronUp :size="17" />
                </button>
                <button
                  type="button"
                  class="ls-move"
                  :disabled="saving || idx === sections.length - 1"
                  :aria-label="`下移 ${section.title}`"
                  @click="moveSection(section, 1)"
                >
                  <ChevronDown :size="17" />
                </button>
              </span>
              <button
                type="button"
                class="ls-switch"
                :class="{ 'is-on': section.visible }"
                :disabled="saving"
                role="switch"
                :aria-checked="section.visible"
                :aria-label="section.title"
                @click="toggleSection(section)"
              ></button>
            </div>
          </div>
          <p v-else class="ls-empty">当前主题下暂无集合</p>
        </section>
      </template>
    </div>
  </StreamShell>
</template>

<style scoped>
.ls-wrap {
  padding: 26px clamp(16px, 5vw, 96px) 56px;
}
.ls-h1 {
  margin: 0;
  font-size: 56px;
  font-weight: var(--ax-fw-black);
  line-height: 1.05;
  letter-spacing: -0.01em;
  color: var(--ax-s-text);
}
@media (max-width: 768px) {
  .ls-h1 {
    font-size: 40px;
  }
}
.ls-group {
  margin-top: 34px;
}
.ls-gtitle {
  margin: 0 0 14px;
  font-size: 20px;
  font-weight: var(--ax-fw-bold);
  color: var(--ax-s-text);
}
.ls-error {
  margin-top: 36px;
  font-size: 15px;
  color: var(--ax-s-text-2);
}
.ls-retry {
  margin-top: 12px;
  height: 44px;
  padding: 0 26px;
  border-radius: 22px;
  border: 1px solid var(--ax-s-border);
  background: var(--ax-s-pill-active-bg);
  color: var(--ax-s-text);
  font-size: 15px;
  font-weight: var(--ax-fw-semibold);
  font-family: inherit;
  cursor: pointer;
}
.ls-empty {
  margin: 0;
  font-size: 15px;
  color: var(--ax-s-text-2);
}

/* ---------- 默认主题：选中＝大圆角卡（粗竖条＋粗标题），未选＝裸行（细竖线） ---------- */
.ls-themes {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.ls-theme {
  display: flex;
  align-items: center;
  gap: 14px;
  width: 100%;
  min-height: 64px;
  padding: 14px 18px;
  border: 1px solid transparent;
  border-radius: var(--ax-radius-card);
  background: transparent;
  color: var(--ax-s-text);
  font-family: inherit;
  text-align: left;
  cursor: pointer;
  transition:
    background-color var(--ax-dur-base) var(--ax-ease-standard),
    border-color var(--ax-dur-base) var(--ax-ease-standard),
    scale var(--ax-press-dur) var(--ax-ease-spring);
}
.ls-theme:active {
  scale: var(--ax-press-scale);
}
.ls-theme:disabled {
  cursor: default;
}
.ls-theme__bar {
  flex: none;
  width: 3px;
  height: 26px;
  border-radius: var(--ax-radius-pill);
  background: var(--ax-s-border);
  transition:
    width var(--ax-dur-base) var(--ax-ease-standard),
    background-color var(--ax-dur-base) var(--ax-ease-standard);
}
.ls-theme__title {
  font-size: 17px;
  font-weight: var(--ax-fw-medium);
  transition: font-weight var(--ax-dur-base) var(--ax-ease-standard);
}
.ls-theme--on {
  background: var(--ax-s-panel-bg);
  border-color: var(--ax-s-border);
  box-shadow: var(--ax-s-shadow-pill);
}
.ls-theme--on .ls-theme__bar {
  width: 6px;
  background: var(--ax-s-text);
}
.ls-theme--on .ls-theme__title {
  font-weight: var(--ax-fw-bold);
}

/* ---------- 集合行 ---------- */
.ls-sections {
  border: 1px solid var(--ax-s-border);
  border-radius: var(--ax-radius-card);
  background: var(--ax-s-panel-bg);
  overflow: hidden;
}
.ls-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 60px;
  padding: 8px 10px 8px 18px;
}
.ls-row + .ls-row {
  border-top: 1px solid var(--ax-s-divider);
}
.ls-row__title {
  flex: 1;
  min-width: 0;
  font-size: 16px;
  font-weight: var(--ax-fw-medium);
  color: var(--ax-s-text);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.ls-row__moves {
  display: flex;
  flex: none;
  gap: 2px;
}
.ls-move {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  padding: 0;
  border: none;
  border-radius: 50%;
  background: transparent;
  color: var(--ax-s-text-2);
  cursor: pointer;
  transition: scale var(--ax-press-dur) var(--ax-ease-spring);
}
.ls-move:active {
  scale: var(--ax-press-scale);
}
.ls-move:disabled {
  opacity: 0.35;
  cursor: default;
}

/* 开关：与全站同模（44×24 轨道＋20px 钮、52×44 命中区），
   配色换片库面等价位：关＝--ax-s-slider-bg 灰轨＋--ax-s-strip-num-bg 钮，
   开＝--ax-s-text 轨（浅态黑/深态白，钮色随 strip-num 双态令牌自动反转） */
.ls-switch {
  position: relative;
  flex: none;
  width: 52px;
  height: 44px;
  min-height: 44px;
  padding: 0;
  border: 0;
  background: none;
  cursor: pointer;
}
.ls-switch::before {
  content: '';
  position: absolute;
  left: 4px;
  top: 10px;
  width: 44px;
  height: 24px;
  border-radius: var(--ax-radius-pill);
  background: var(--ax-s-slider-bg);
  transition: background var(--ax-dur-ui) var(--ax-ease-standard);
}
.ls-switch::after {
  content: '';
  position: absolute;
  top: 12px;
  left: 6px;
  width: 20px;
  height: 20px;
  border-radius: 50%;
  background: var(--ax-s-strip-num-bg);
  box-shadow: var(--ax-shadow-seg);
  transition: left var(--ax-dur-ui) var(--ax-ease-standard);
}
.ls-switch.is-on::before {
  background: var(--ax-s-text);
}
.ls-switch.is-on::after {
  left: 26px;
}
.ls-switch:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

@media (prefers-reduced-motion: reduce) {
  .ls-theme,
  .ls-theme__bar,
  .ls-theme__title,
  .ls-move,
  .ls-switch::before,
  .ls-switch::after {
    transition: none;
  }
}
</style>
