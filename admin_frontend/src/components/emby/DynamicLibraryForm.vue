<script setup lang="ts">
/**
 * 动态媒体库表单（新建 / 编辑规则共用，2026-11-28）。
 *
 * 规则字段与后端 dynamic_library.normalize_rule 一一对应；表单字典
 * （榜单源/流派/排序/刷新档）全部由后端注册表下发渲染，不可用榜单源
 * 置灰并展示原因。预览走后端试算接口：三段统计（榜单返回 → 本地
 * 命中 → 条件过滤后 → 实际收录）+ 前 30 名海报墙。
 */
import { computed, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import {
  createDynamicLibrary,
  fetchDynamicLibrarySources,
  previewDynamicLibrary,
  updateDynamicLibrary,
} from '@/api/admin'
import { fetchPeople, type PersonRow } from '@/api/people'
import type {
  DynamicPreviewResult,
  DynamicRule,
  DynamicSourcesPayload,
  EmbyLibrary,
} from '@/types'

const props = defineProps<{
  visible: boolean
  /** null = 新建；否则为编辑该库的规则 */
  library: EmbyLibrary | null
}>()
const emit = defineEmits<{
  (e: 'update:visible', value: boolean): void
  (e: 'saved'): void
}>()

const sources = ref<DynamicSourcesPayload | null>(null)
const loadingDict = ref(false)
const saving = ref(false)
const previewing = ref(false)
const preview = ref<DynamicPreviewResult | null>(null)

const name = ref('')
const form = reactive({
  content_types: ['movie', 'series'] as string[],
  source_library_ids: [] as number[],
  chart_source: '' as string,
  chart_media_kind: 'all',
  chart_window: 'week',
  chart_pages: 2,
  genres: [] as string[],
  year_min: null as number | null,
  year_max: null as number | null,
  rating_min: null as number | null,
  media_sources: [] as string[],
  resolutions: [] as string[],
  sort: 'rating',
  limit: 50,
  refresh_mode: 'daily',
  refresh_time: '04:30',
  refresh_weekday: 0,
})

/** 演员选人：value 编码 t:<tmdb_id> / n:<姓名>，行数据另存一张表 */
const personValue = ref<string | null>(null)
const personRows = ref<PersonRow[]>([])
const personLoading = ref(false)
const personMap = new Map<string, PersonRow>()

function personKeyOf(row: PersonRow): string {
  return row.tmdb_id ? `t:${row.tmdb_id}` : `n:${row.name}`
}

async function searchPeople(q: string) {
  if (!q.trim()) {
    personRows.value = []
    return
  }
  personLoading.value = true
  try {
    const d = await fetchPeople({ q: q.trim(), limit: 20 })
    personRows.value = d.items
    for (const row of d.items) personMap.set(personKeyOf(row), row)
  } catch {
    personRows.value = []
  } finally {
    personLoading.value = false
  }
}

const chartMeta = computed(() =>
  sources.value?.charts.find((c) => c.id === form.chart_source) ?? null)
const sortOptions = computed(() => {
  const all = sources.value?.sorts ?? []
  // 没选榜单时「榜单顺序」不可选（后端也会拦，表单先挡住）
  return form.chart_source ? all : all.filter((s) => s.value !== 'chart')
})
const isEdit = computed(() => props.library !== null)
const title = computed(() => (isEdit.value ? `编辑动态库规则 · ${props.library?.name}` : '新建动态媒体库'))

function defaultForm() {
  name.value = ''
  form.content_types = ['movie', 'series']
  form.source_library_ids = []
  form.chart_source = ''
  form.chart_media_kind = 'all'
  form.chart_window = 'week'
  form.chart_pages = 2
  form.genres = []
  form.year_min = null
  form.year_max = null
  form.rating_min = null
  form.media_sources = []
  form.resolutions = []
  form.sort = 'rating'
  form.limit = sources.value?.default_limit ?? 50
  form.refresh_mode = 'daily'
  form.refresh_time = '04:30'
  form.refresh_weekday = 0
  personValue.value = null
  personRows.value = []
  preview.value = null
}

function fillFromRule(rule: DynamicRule) {
  form.content_types = [...(rule.content_types ?? ['movie', 'series'])]
  form.source_library_ids = [...(rule.source_library_ids ?? [])]
  form.chart_source = rule.chart?.source ?? ''
  form.chart_media_kind = rule.chart?.media_kind ?? 'all'
  form.chart_window = rule.chart?.window ?? 'week'
  form.chart_pages = rule.chart?.pages ?? 2
  form.genres = [...(rule.filters?.genres ?? [])]
  form.year_min = rule.filters?.year_min ?? null
  form.year_max = rule.filters?.year_max ?? null
  form.rating_min = rule.filters?.rating_min ?? null
  form.media_sources = [...(rule.filters?.media_sources ?? [])]
  form.resolutions = [...(rule.filters?.resolutions ?? [])]
  form.sort = rule.sort ?? 'rating'
  form.limit = rule.limit ?? 50
  form.refresh_mode = rule.refresh?.mode ?? 'daily'
  form.refresh_time = rule.refresh?.time ?? '04:30'
  form.refresh_weekday = rule.refresh?.weekday ?? 0
  if (rule.filters?.person_tmdb_id) {
    personValue.value = `t:${rule.filters.person_tmdb_id}`
    personRows.value = [{
      key: personValue.value, name: rule.filters.person_name || `TMDB ${rule.filters.person_tmdb_id}`,
      image: null, tmdb_id: rule.filters.person_tmdb_id, credits_count: 0, works_count: 0,
    }]
    personMap.set(personValue.value, personRows.value[0])
  } else if (rule.filters?.person_name) {
    personValue.value = `n:${rule.filters.person_name}`
    personRows.value = [{
      key: personValue.value, name: rule.filters.person_name,
      image: null, tmdb_id: null, credits_count: 0, works_count: 0,
    }]
    personMap.set(personValue.value, personRows.value[0])
  } else {
    personValue.value = null
    personRows.value = []
  }
  preview.value = null
}

async function loadDict() {
  if (sources.value) return
  loadingDict.value = true
  try {
    sources.value = await fetchDynamicLibrarySources()
  } catch {
    ElMessage.error('动态库表单字典加载失败')
  } finally {
    loadingDict.value = false
  }
}

watch(
  () => props.visible,
  async (open) => {
    if (!open) return
    await loadDict()
    if (props.library?.dynamic?.rule) {
      name.value = props.library.name
      fillFromRule(props.library.dynamic.rule)
    } else {
      defaultForm()
      if (props.library) name.value = props.library.name
    }
  },
)

function buildRule(): DynamicRule {
  const person = personValue.value ? personMap.get(personValue.value) : undefined
  return {
    content_types: form.content_types,
    source_library_ids: form.source_library_ids,
    chart: form.chart_source
      ? {
          source: form.chart_source,
          media_kind: form.chart_media_kind,
          window: chartMeta.value?.windows?.length ? form.chart_window : null,
          pages: form.chart_pages,
        }
      : null,
    filters: {
      genres: form.genres,
      year_min: form.year_min,
      year_max: form.year_max,
      rating_min: form.rating_min,
      person_tmdb_id: person?.tmdb_id ?? null,
      person_name: person ? person.name : null,
      media_sources: form.media_sources,
      resolutions: form.resolutions,
    },
    sort: form.sort,
    limit: form.limit,
    refresh: {
      mode: form.refresh_mode,
      time: form.refresh_time,
      weekday: form.refresh_weekday,
    },
  }
}

async function runPreview() {
  previewing.value = true
  try {
    preview.value = await previewDynamicLibrary(buildRule())
  } catch (e) {
    preview.value = null
    ElMessage.error(e instanceof Error ? e.message : '预览失败')
  } finally {
    previewing.value = false
  }
}

async function save() {
  if (!isEdit.value && !name.value.trim()) {
    ElMessage.warning('请填库名')
    return
  }
  saving.value = true
  try {
    if (isEdit.value && props.library) {
      await updateDynamicLibrary(props.library.id, buildRule())
      ElMessage.success('规则已保存（下次刷新生效，也可在卡片上点「刷新」立即生效）')
    } else {
      const res = await createDynamicLibrary({
        name: name.value.trim(),
        rule: buildRule(),
      })
      if (res.refresh?.status === 'ok') {
        ElMessage.success(`动态库已创建并完成首刷：${res.dynamic?.member_count ?? 0} 个成员`)
      } else {
        ElMessage.warning(`动态库已创建，但首刷未成功：${res.refresh?.error || '成员为空或榜单异常'}（已保留空成员，可改规则后在卡片上点刷新）`)
      }
    }
    emit('saved')
    emit('update:visible', false)
  } catch (e) {
    ElMessage.error(e instanceof Error ? e.message : '保存失败')
  } finally {
    saving.value = false
  }
}

const WEEKDAYS = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']
</script>

<template>
  <el-dialog
    :model-value="visible"
    :title="title"
    width="760px"
    :close-on-click-modal="false"
    @update:model-value="(v: boolean) => emit('update:visible', v)"
  >
    <el-form v-loading="loadingDict" label-width="104px" class="dyn-form">
      <el-form-item v-if="!isEdit" label="库名">
        <el-input v-model="name" placeholder="如：本周热门电影" maxlength="60" />
      </el-form-item>
      <el-form-item label="内容类型">
        <el-checkbox-group v-model="form.content_types">
          <el-checkbox value="movie">电影</el-checkbox>
          <el-checkbox value="series">剧集</el-checkbox>
        </el-checkbox-group>
      </el-form-item>
      <el-form-item label="来源库">
        <el-select
          v-model="form.source_library_ids"
          multiple
          clearable
          placeholder="不限（全部普通库）"
          style="width: 100%"
        >
          <el-option
            v-for="lib in sources?.libraries ?? []"
            :key="lib.id"
            :label="lib.name"
            :value="lib.id"
          />
        </el-select>
      </el-form-item>

      <el-divider content-position="left">榜单（可选）</el-divider>
      <el-form-item label="榜单源">
        <el-select v-model="form.chart_source" clearable placeholder="不使用榜单" style="width: 100%">
          <el-option
            v-for="c in sources?.charts ?? []"
            :key="c.id"
            :label="c.available ? c.name : `${c.name}（${c.reason ?? '暂不可用'}）`"
            :value="c.id"
            :disabled="!c.available"
          />
        </el-select>
      </el-form-item>
      <template v-if="form.chart_source">
        <el-form-item label="榜单范围">
          <el-select v-model="form.chart_media_kind">
            <el-option
              v-for="k in chartMeta?.media_kinds ?? ['movie', 'tv', 'all']"
              :key="k"
              :label="k === 'movie' ? '电影' : k === 'tv' ? '剧集' : '电影+剧集'"
              :value="k"
            />
          </el-select>
          <el-select
            v-if="chartMeta?.windows?.length"
            v-model="form.chart_window"
            style="margin-left: 8px"
          >
            <el-option
              v-for="w in chartMeta.windows"
              :key="w"
              :label="w === 'day' ? '今日' : '本周'"
              :value="w"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="榜单页数">
          <el-input-number v-model="form.chart_pages" :min="1" :max="5" />
          <span class="dyn-hint">每页 20 条；页数越多本地命中越多</span>
        </el-form-item>
      </template>

      <el-divider content-position="left">本地条件（可叠加）</el-divider>
      <el-form-item label="流派">
        <el-select
          v-model="form.genres"
          multiple
          filterable
          clearable
          placeholder="不限"
          style="width: 100%"
        >
          <el-option v-for="g in sources?.genres ?? []" :key="g" :label="g" :value="g" />
        </el-select>
      </el-form-item>
      <el-form-item label="年份">
        <el-input-number v-model="form.year_min" :min="1900" :max="2100" placeholder="最早" controls-position="right" />
        <span class="dyn-dash">—</span>
        <el-input-number v-model="form.year_max" :min="1900" :max="2100" placeholder="最晚" controls-position="right" />
      </el-form-item>
      <el-form-item label="评分不低于">
        <el-input-number
          v-model="form.rating_min"
          :min="0"
          :max="10"
          :step="0.1"
          :precision="1"
          placeholder="不限"
          controls-position="right"
        />
      </el-form-item>
      <el-form-item label="演员">
        <el-select
          v-model="personValue"
          filterable
          remote
          clearable
          :remote-method="searchPeople"
          :loading="personLoading"
          placeholder="输入演员名搜索（可不填）"
          style="width: 100%"
        >
          <el-option
            v-for="row in personRows"
            :key="personKeyOf(row)"
            :label="`${row.name}（${row.works_count} 部作品）`"
            :value="personKeyOf(row)"
          />
        </el-select>
      </el-form-item>
      <el-form-item label="发行来源">
        <el-select v-model="form.media_sources" multiple clearable placeholder="不限" style="width: 100%">
          <el-option v-for="s in sources?.media_sources ?? []" :key="s" :label="s" :value="s" />
        </el-select>
        <div class="dyn-hint">按文件名识别；剧集没有文件名，这两个条件只对电影生效</div>
      </el-form-item>
      <el-form-item label="分辨率">
        <el-select v-model="form.resolutions" multiple clearable placeholder="不限" style="width: 100%">
          <el-option v-for="r in sources?.resolutions ?? []" :key="r" :label="r" :value="r" />
        </el-select>
      </el-form-item>

      <el-divider content-position="left">排序与刷新</el-divider>
      <el-form-item label="排序">
        <el-select v-model="form.sort">
          <el-option v-for="s in sortOptions" :key="s.value" :label="s.label" :value="s.value" />
        </el-select>
      </el-form-item>
      <el-form-item label="成员上限">
        <el-input-number v-model="form.limit" :min="0" :max="sources?.hard_limit ?? 1000" />
        <span class="dyn-hint">0 = 不限（硬顶 {{ sources?.hard_limit ?? 1000 }}）</span>
      </el-form-item>
      <el-form-item label="刷新计划">
        <el-select v-model="form.refresh_mode">
          <el-option
            v-for="m in sources?.refresh_modes ?? []"
            :key="m.value"
            :label="m.label"
            :value="m.value"
          />
        </el-select>
        <el-input
          v-if="form.refresh_mode === 'daily' || form.refresh_mode === 'weekly'"
          v-model="form.refresh_time"
          placeholder="04:30"
          style="width: 90px; margin-left: 8px"
        />
        <el-select
          v-if="form.refresh_mode === 'weekly'"
          v-model="form.refresh_weekday"
          style="width: 90px; margin-left: 8px"
        >
          <el-option v-for="(d, i) in WEEKDAYS" :key="d" :label="d" :value="i" />
        </el-select>
      </el-form-item>

      <el-form-item label="预览">
        <el-button :loading="previewing" @click="runPreview">按当前规则试算</el-button>
        <div v-if="preview" class="dyn-preview">
          <p class="dyn-stats">
            <template v-if="preview.stats.chart_returned">
              榜单返回 {{ preview.stats.chart_returned }} 条 → 本地命中 {{ preview.stats.matched_local }} 条 →
            </template>
            条件过滤后 {{ preview.stats.after_filters }} 条 → 实际收录 {{ preview.total }} 条
          </p>
          <div class="dyn-wall">
            <div v-for="it in preview.items" :key="it.item_id" class="dyn-poster" :title="it.name">
              <img v-if="it.poster_url" :src="it.poster_url" :alt="it.name" loading="lazy" />
              <div v-else class="dyn-poster-empty">{{ it.name }}</div>
              <div class="dyn-poster-name">
                {{ it.rank + 1 }}. {{ it.name }}
                <span v-if="it.production_year">（{{ it.production_year }}）</span>
              </div>
            </div>
          </div>
        </div>
      </el-form-item>
    </el-form>

    <template #footer>
      <el-button @click="emit('update:visible', false)">取消</el-button>
      <el-button type="primary" :loading="saving" @click="save">
        {{ isEdit ? '保存规则' : '创建并首刷' }}
      </el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.dyn-hint { margin-left: 8px; font-size: var(--ax-fs-aux); opacity: 0.75; }
.dyn-dash { margin: 0 6px; opacity: 0.6; }
.dyn-preview { margin-top: 10px; }
.dyn-stats { font-size: var(--ax-fs-aux); margin: 0 0 8px; }
.dyn-wall { display: flex; flex-wrap: wrap; gap: 8px; max-height: 300px; overflow-y: auto; }
.dyn-poster { width: 84px; }
.dyn-poster img { width: 84px; height: 126px; object-fit: cover; border-radius: 4px; display: block; }
.dyn-poster-empty {
  width: 84px; height: 126px; border-radius: 4px; display: flex; align-items: center;
  justify-content: center; text-align: center; padding: 4px; font-size: var(--ax-fs-micro);
  background: var(--el-fill-color-light); color: var(--el-text-color-secondary);
  overflow: hidden;
}
.dyn-poster-name {
  font-size: var(--ax-fs-micro); margin-top: 2px; line-height: 1.3;
  overflow: hidden; text-overflow: ellipsis; display: -webkit-box;
  -webkit-line-clamp: 2; -webkit-box-orient: vertical;
}
</style>
