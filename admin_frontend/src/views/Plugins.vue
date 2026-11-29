<script setup lang="ts">
/**
 * 插件管理（插件体系一期 + 批 0 生命周期补全）
 *
 * 数据来自后端插件注册表（GET /api/admin/plugins）：内置官方插件与
 * 管理员安装的签名包都在这一张表里。三动作口径（design-4 第四节）：
 * - 停用：热生效——接口立即 404、事件停投、计划任务停跑、元数据
 *   来源摘除，不重启进程；配置与数据全保留，随时可再开启。
 * - 卸载：清插件自有区（配置 + KV；包插件另删安装文件）；业务数据
 *   默认保留，须在卸载对话框勾选并输入插件 id 复核才一并清理。
 *   内置插件卸载落墓碑行（不会被版本升级自动装回），可在「已卸载」
 *   筛选里一键重新安装（当前版本 + 出厂配置）。
 *
 * 安装只接受官方签名的 *.aetrixpkg 包（后端验签，不过直接拒）；
 * 每个插件的配置表单按其清单 config_spec 自动渲染（与能力中心
 * 同一套字段口径），secret 字段留空/掩码表示不改。
 */
import { computed, onMounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { PackagePlus, Puzzle, RefreshCw, RotateCcw, Trash2 } from 'lucide-vue-next'
import { PageHeader, SectionCard } from '@/components/ui'
import DataTable from '@/components/DataTable.vue'
import type { DataColumn } from '@/components/DataTable.vue'
import {
  disablePlugin,
  enablePlugin,
  fetchPlugin,
  fetchPluginPurgePreview,
  fetchPlugins,
  installPlugin,
  purgePluginData,
  reinstallPlugin,
  savePluginConfig,
  uninstallPlugin,
  type PluginDetail,
  type PluginPurgePreview,
  type PluginSummary,
} from '@/api/admin'

const plugins = ref<PluginSummary[]>([])
const loading = ref(false)
/** DataTable 的 error 是字符串消息（空串 = 无错误），与 Admins.vue 同口径 */
const loadError = ref('')
const switching = ref<string | null>(null)
const installing = ref(false)
const statusFilter = ref('all')

const drawerOpen = ref(false)
const detail = ref<PluginDetail | null>(null)
const detailLoading = ref(false)
const configDraft = ref<Record<string, unknown>>({})
const savingConfig = ref(false)

const uninstallOpen = ref(false)
const uninstallRow = ref<PluginSummary | null>(null)
const purgeChecked = ref(false)
const purgePreview = ref<PluginPurgePreview | null>(null)
const purgeLoading = ref(false)
const purgeConfirmId = ref('')
const uninstallBusy = ref(false)

const columns: DataColumn[] = [
  { key: 'plugin', label: '插件', minWidth: 220, mobile: 'title' },
  { key: 'version', label: '版本', width: 90 },
  { key: 'signature_status', label: '签名', width: 110 },
  { key: 'source', label: '来源', width: 90 },
  { key: 'status', label: '状态', width: 110 },
  { key: 'enabled', label: '启用', width: 80 },
  { key: 'actions', label: '操作', width: 190 },
]

const STATUS_TEXT: Record<string, string> = {
  enabled: '已启用',
  disabled: '已停用',
  error: '异常',
  uninstalled: '已卸载',
}
const SIGN_TEXT: Record<string, string> = {
  builtin: '内置',
  official: '官方签名',
  unsigned: '未签名',
}

const visiblePlugins = computed(() =>
  statusFilter.value === 'all'
    ? plugins.value
    : plugins.value.filter((p) => p.status === statusFilter.value),
)

const detailPendingText = computed(() => {
  const counts = detail.value?.pending_counts || {}
  return Object.entries(counts)
    .filter(([, v]) => v > 0)
    .map(([k, v]) => `${k} ${v}`)
    .join('、')
})

const canConfirmUninstall = computed(
  () =>
    !purgeChecked.value ||
    (purgePreview.value !== null &&
      purgeConfirmId.value === uninstallRow.value?.id),
)

async function load() {
  loading.value = true
  loadError.value = ''
  try {
    const res = await fetchPlugins()
    plugins.value = res.plugins || []
  } catch {
    loadError.value = '插件列表加载失败'
  } finally {
    loading.value = false
  }
}

async function toggle(row: PluginSummary, on: unknown) {
  const target = on === true
  if (!target) {
    // 停用先确认：讲清影响面，有待办计数时一并摆出来（design-4 R6）
    let countText = ''
    try {
      const d = await fetchPlugin(row.id)
      countText = Object.entries(d.pending_counts || {})
        .filter(([, v]) => v > 0)
        .map(([k, v]) => `${k} ${v}`)
        .join('、')
    } catch {
      // 计数拿不到不拦停用，确认框用通用文案
    }
    try {
      await ElMessageBox.confirm(
        `停用「${row.name}」？停用后它的接口立即不可用、事件停投、计划任务停跑；` +
          `配置与数据都保留，随时可再开启。` +
          (countText ? `当前待办：${countText}，停用期间将无法处理。` : ''),
        '停用插件',
        { type: 'warning', confirmButtonText: '停用', cancelButtonText: '取消' },
      )
    } catch {
      await load()
      return
    }
  }
  switching.value = row.id
  try {
    const updated = target ? await enablePlugin(row.id) : await disablePlugin(row.id)
    row.status = updated.status
    ElMessage.success(target ? `已启用 ${row.name}` : `已停用 ${row.name}（立即生效）`)
  } catch {
    // request 层已弹错误；开关状态以下一次 load 为准
    await load()
  } finally {
    switching.value = null
  }
}

async function openDetail(row: PluginSummary) {
  drawerOpen.value = true
  detailLoading.value = true
  detail.value = null
  try {
    const d = await fetchPlugin(row.id)
    detail.value = d
    configDraft.value = { ...(d.config || {}) }
  } finally {
    detailLoading.value = false
  }
}

async function saveConfig() {
  if (!detail.value) return
  savingConfig.value = true
  try {
    const d = await savePluginConfig(detail.value.id, configDraft.value)
    detail.value = d
    configDraft.value = { ...(d.config || {}) }
    ElMessage.success('配置已保存')
  } finally {
    savingConfig.value = false
  }
}

async function onInstallFile(ev: Event) {
  const input = ev.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  installing.value = true
  try {
    const d = await installPlugin(file)
    ElMessage.success(`已安装 ${d.name} ${d.version}（官方签名验签通过）`)
    await load()
  } finally {
    installing.value = false
  }
}

function openUninstall(row: PluginSummary) {
  uninstallRow.value = row
  purgeChecked.value = false
  purgePreview.value = null
  purgeConfirmId.value = ''
  uninstallOpen.value = true
}

watch(purgeChecked, async (on) => {
  if (!on || !uninstallRow.value) return
  purgeLoading.value = true
  try {
    purgePreview.value = await fetchPluginPurgePreview(uninstallRow.value.id)
  } catch {
    purgePreview.value = null
  } finally {
    purgeLoading.value = false
  }
})

async function confirmUninstall() {
  const row = uninstallRow.value
  if (!row) return
  uninstallBusy.value = true
  try {
    if (purgeChecked.value) {
      // 清业务数据要求插件先不在启用态：先停用，再清，最后卸载
      if (row.status === 'enabled') await disablePlugin(row.id)
      await purgePluginData(row.id, purgeConfirmId.value)
    }
    await uninstallPlugin(row.id)
    ElMessage.success(`已卸载 ${row.name}`)
    uninstallOpen.value = false
    await load()
  } finally {
    uninstallBusy.value = false
  }
}

async function onReinstall(row: PluginSummary) {
  try {
    await ElMessageBox.confirm(
      `重新安装「${row.name}」？将以当前版本 + 出厂配置启用（插件配置不恢复）；` +
        '卸载时保留的业务数据会继续可用。',
      '重新安装',
      { confirmButtonText: '重新安装', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  const d = await reinstallPlugin(row.id)
  ElMessage.success(`已重新安装 ${d.name} ${d.version}`)
  await load()
}

onMounted(load)
</script>

<template>
  <div class="plugins-page">
    <PageHeader title="插件管理" subtitle="启停热生效：停用后接口、事件、计划任务与元数据来源立即断开，不重启服务">
      <template #actions>
        <label class="install-btn" :class="{ disabled: installing }">
          <PackagePlus :size="16" />
          <span>{{ installing ? '安装中…' : '安装插件包' }}</span>
          <input type="file" accept=".aetrixpkg" hidden :disabled="installing" @change="onInstallFile" />
        </label>
        <el-button :icon="RefreshCw" :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <SectionCard title="插件列表" :icon="Puzzle">
      <el-alert
        type="info"
        :closable="false"
        title="安装只接受官方签名的 .aetrixpkg 包，验签不过会被直接拒绝。停用保留一切（配置与数据都在）；卸载清掉插件自有区（配置与自有数据），业务数据默认保留、勾选才一并清理；内置插件卸载后可一键重装。"
        style="margin-bottom: 12px"
      />
      <el-radio-group v-model="statusFilter" size="small" style="margin-bottom: 12px">
        <el-radio-button value="all">全部</el-radio-button>
        <el-radio-button value="enabled">已启用</el-radio-button>
        <el-radio-button value="disabled">已停用</el-radio-button>
        <el-radio-button value="error">异常</el-radio-button>
        <el-radio-button value="uninstalled">已卸载</el-radio-button>
      </el-radio-group>
      <DataTable
        :rows="visiblePlugins"
        :columns="columns"
        :loading="loading"
        :error="loadError"
        empty="暂无插件"
        row-key="id"
        @retry="load"
      >
        <template #cell-plugin="{ row }">
          <div class="plugin-name">{{ row.name }}</div>
          <div class="plugin-id">{{ row.id }}</div>
          <div class="plugin-desc">{{ row.description }}</div>
        </template>
        <template #cell-signature_status="{ row }">
          <el-tag :type="row.signature_status === 'unsigned' ? 'danger' : 'success'" size="small">
            {{ SIGN_TEXT[row.signature_status] || row.signature_status }}
          </el-tag>
        </template>
        <template #cell-source="{ row }">
          {{ row.source === 'builtin' ? '内置' : row.source === 'store' ? '商店' : '上传' }}
        </template>
        <template #cell-status="{ row }">
          <el-tag
            :type="
              row.status === 'enabled'
                ? 'success'
                : row.status === 'error'
                  ? 'danger'
                  : row.status === 'uninstalled'
                    ? 'warning'
                    : 'info'
            "
            size="small"
          >
            {{ STATUS_TEXT[row.status] || row.status }}
          </el-tag>
          <div v-if="row.error_count" class="plugin-err">错误 {{ row.error_count }} 次</div>
        </template>
        <template #cell-enabled="{ row }">
          <el-switch
            v-if="row.status !== 'uninstalled'"
            :model-value="row.status === 'enabled'"
            :loading="switching === row.id"
            @change="(v: string | number | boolean) => toggle(row, v)"
          />
          <span v-else class="uninstalled-dash">—</span>
        </template>
        <template #cell-actions="{ row }">
          <el-button size="small" @click="openDetail(row)">详情 / 配置</el-button>
          <el-button
            v-if="row.status === 'uninstalled' && row.source === 'builtin'"
            size="small"
            type="primary"
            :icon="RotateCcw"
            @click="onReinstall(row)"
          >
            重新安装
          </el-button>
          <el-button
            v-if="row.status !== 'uninstalled'"
            size="small"
            type="danger"
            :icon="Trash2"
            @click="openUninstall(row)"
          />
        </template>
      </DataTable>
    </SectionCard>

    <el-dialog v-model="uninstallOpen" title="卸载插件" width="520px">
      <template v-if="uninstallRow">
        <p v-if="uninstallRow.source === 'builtin'" class="uninstall-copy">
          卸载「{{ uninstallRow.name }}」：插件配置与自有数据会被清除，接口、事件与计划任务随之断开；
          <b>业务数据默认保留</b>，之后可在「已卸载」里一键重新安装（当前版本 + 出厂配置）。
        </p>
        <p v-else class="uninstall-copy">
          卸载「{{ uninstallRow.name }}」：插件配置、自有数据与安装文件会被一并删除；
          <b>业务数据默认保留</b>；重新安装需再次上传签名包。
        </p>
        <template v-if="uninstallRow.data_scope.length">
          <el-checkbox v-model="purgeChecked">
            同时删除该插件的全部业务数据（不可恢复）
          </el-checkbox>
          <div v-if="purgeChecked" class="purge-box">
            <div v-if="purgeLoading" class="purge-hint">正在统计各表行数…</div>
            <template v-else-if="purgePreview">
              <div v-for="(n, t) in purgePreview.tables" :key="t" class="purge-row">
                {{ t }}：{{ n }} 行
              </div>
              <el-input
                v-model="purgeConfirmId"
                :placeholder="`输入插件 id「${uninstallRow.id}」确认删除`"
                style="margin-top: 8px"
              />
            </template>
            <div v-else class="purge-hint">行数统计失败，请取消后重试。</div>
          </div>
        </template>
      </template>
      <template #footer>
        <el-button @click="uninstallOpen = false">取消</el-button>
        <el-button
          type="danger"
          :loading="uninstallBusy"
          :disabled="!canConfirmUninstall"
          @click="confirmUninstall"
        >
          卸载
        </el-button>
      </template>
    </el-dialog>

    <el-drawer v-model="drawerOpen" title="插件详情" size="520px">
      <div v-loading="detailLoading">
        <template v-if="detail">
          <el-descriptions :column="1" border>
            <el-descriptions-item label="名称">{{ detail.name }}</el-descriptions-item>
            <el-descriptions-item label="ID">{{ detail.id }}</el-descriptions-item>
            <el-descriptions-item label="版本">{{ detail.version }}</el-descriptions-item>
            <el-descriptions-item label="状态">
              {{ STATUS_TEXT[detail.status] || detail.status }}
            </el-descriptions-item>
            <el-descriptions-item label="签名">
              {{ SIGN_TEXT[detail.signature_status] || detail.signature_status }}
            </el-descriptions-item>
            <el-descriptions-item label="作者">{{ detail.author || '—' }}</el-descriptions-item>
            <el-descriptions-item label="能力">
              {{ detail.capabilities.join('、') || '—' }}
            </el-descriptions-item>
            <el-descriptions-item label="权限清单">
              <div v-for="p in detail.permissions" :key="p">{{ p }}</div>
              <span v-if="!detail.permissions.length">—</span>
            </el-descriptions-item>
            <el-descriptions-item v-if="detailPendingText" label="待办">
              {{ detailPendingText }}
            </el-descriptions-item>
            <el-descriptions-item label="安装时间">
              {{ detail.installed_at || '—' }}
            </el-descriptions-item>
            <el-descriptions-item label="最近变更">
              {{ detail.updated_at || '—' }}
            </el-descriptions-item>
            <el-descriptions-item v-if="detail.last_error" label="最近错误">
              {{ detail.last_error }}
            </el-descriptions-item>
          </el-descriptions>

          <template v-if="detail.status === 'uninstalled'">
            <el-alert
              type="info"
              :closable="false"
              title="该插件已卸载，配置已清除；重新安装后以出厂配置启用。"
              style="margin-top: 16px"
            />
          </template>
          <template v-else>
            <h4 class="config-title">配置</h4>
            <div v-if="!detail.config_spec.length" class="no-config">该插件没有可配置项。</div>
            <el-form v-else label-width="110px">
              <el-form-item v-for="f in detail.config_spec" :key="f.key" :label="f.label || f.key">
                <el-switch v-if="f.type === 'bool'" v-model="configDraft[f.key] as boolean" />
                <el-input-number
                  v-else-if="f.type === 'int'"
                  v-model="configDraft[f.key] as number"
                  controls-position="right"
                />
                <el-select v-else-if="f.type === 'select'" v-model="configDraft[f.key] as string">
                  <el-option v-for="o in f.options || []" :key="o" :label="o" :value="o" />
                </el-select>
                <el-input
                  v-else-if="f.type === 'secret'"
                  v-model="configDraft[f.key] as string"
                  type="password"
                  show-password
                  placeholder="****** 表示不修改"
                />
                <el-input v-else v-model="configDraft[f.key] as string" />
                <div v-if="f.help" class="field-help">{{ f.help }}</div>
              </el-form-item>
              <el-form-item>
                <el-button type="primary" :loading="savingConfig" @click="saveConfig">保存配置</el-button>
              </el-form-item>
            </el-form>
          </template>
        </template>
      </div>
    </el-drawer>
  </div>
</template>

<style scoped>
.plugins-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.install-btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 0 14px;
  height: 32px;
  border-radius: 6px;
  background: var(--el-color-primary);
  color: #fff;
  font-size: 13px;
  cursor: pointer;
}
.install-btn.disabled {
  opacity: 0.6;
  pointer-events: none;
}
.plugin-name {
  font-weight: 600;
}
.plugin-id {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
.plugin-desc {
  font-size: 12px;
  color: var(--el-text-color-regular);
  margin-top: 2px;
}
.plugin-err {
  font-size: 12px;
  color: var(--el-color-danger);
  margin-top: 2px;
}
.uninstalled-dash {
  color: var(--el-text-color-secondary);
}
.uninstall-copy {
  line-height: 1.6;
  margin: 0 0 12px;
}
.purge-box {
  margin: 8px 0 0 24px;
}
.purge-row {
  font-size: 13px;
  line-height: 1.7;
}
.purge-hint {
  font-size: 13px;
  color: var(--el-text-color-secondary);
}
.load-error {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 16px 0;
}
.config-title {
  margin: 20px 0 12px;
}
.no-config {
  color: var(--el-text-color-secondary);
  font-size: 13px;
}
.field-help {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  line-height: 1.4;
}
</style>
