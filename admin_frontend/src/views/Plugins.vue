<script setup lang="ts">
/**
 * 插件管理（插件体系一期）
 *
 * 数据来自后端插件注册表（GET /api/admin/plugins）：内置官方插件与
 * 管理员安装的签名包都在这一张表里。启停是热生效：禁用后插件的
 * 接口立即 404、事件停投、计划任务停跑、元数据来源摘除，不重启
 * 进程；页面文案因此只写「已停用」，不写「已卸载」。
 *
 * 安装只接受官方签名的 *.aetrixpkg 包（后端验签，不过直接拒）；
 * 每个插件的配置表单按其清单 config_spec 自动渲染（与能力中心
 * 同一套字段口径），secret 字段留空/掩码表示不改。
 */
import { onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { PackagePlus, Puzzle, RefreshCw, Trash2 } from 'lucide-vue-next'
import { PageHeader, SectionCard } from '@/components/ui'
import DataTable from '@/components/DataTable.vue'
import type { DataColumn } from '@/components/DataTable.vue'
import {
  disablePlugin,
  enablePlugin,
  fetchPlugin,
  fetchPlugins,
  installPlugin,
  savePluginConfig,
  uninstallPlugin,
  type PluginDetail,
  type PluginSummary,
} from '@/api/admin'

const plugins = ref<PluginSummary[]>([])
const loading = ref(false)
/** DataTable 的 error 是字符串消息（空串 = 无错误），与 Admins.vue 同口径 */
const loadError = ref('')
const switching = ref<string | null>(null)
const installing = ref(false)

const drawerOpen = ref(false)
const detail = ref<PluginDetail | null>(null)
const detailLoading = ref(false)
const configDraft = ref<Record<string, unknown>>({})
const savingConfig = ref(false)

const columns: DataColumn[] = [
  { key: 'plugin', label: '插件', minWidth: 220, mobile: 'title' },
  { key: 'version', label: '版本', width: 90 },
  { key: 'signature_status', label: '签名', width: 110 },
  { key: 'source', label: '来源', width: 90 },
  { key: 'status', label: '状态', width: 110 },
  { key: 'enabled', label: '启用', width: 80 },
  { key: 'actions', label: '操作', width: 170 },
]

const STATUS_TEXT: Record<string, string> = {
  enabled: '已启用',
  disabled: '已停用',
  error: '异常',
}
const SIGN_TEXT: Record<string, string> = {
  builtin: '内置',
  official: '官方签名',
  unsigned: '未签名',
}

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

async function onUninstall(row: PluginSummary) {
  try {
    await ElMessageBox.confirm(
      `卸载插件「${row.name}」？它的自有数据区会一并清除，此操作不可恢复。`,
      '卸载插件',
      { type: 'warning', confirmButtonText: '卸载', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  await uninstallPlugin(row.id)
  ElMessage.success(`已卸载 ${row.name}`)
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

    <SectionCard title="已装插件" :icon="Puzzle">
      <el-alert
        type="info"
        :closable="false"
        title="安装只接受官方签名的 .aetrixpkg 包，验签不过会被直接拒绝。停用 ≠ 卸载：停用保留配置与数据，卸载会清掉插件自有数据区。"
        style="margin-bottom: 12px"
      />
      <DataTable
        :rows="plugins"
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
          <el-tag :type="row.status === 'enabled' ? 'success' : row.status === 'error' ? 'danger' : 'info'" size="small">
            {{ STATUS_TEXT[row.status] || row.status }}
          </el-tag>
          <div v-if="row.error_count" class="plugin-err">错误 {{ row.error_count }} 次</div>
        </template>
        <template #cell-enabled="{ row }">
          <el-switch
            :model-value="row.status === 'enabled'"
            :loading="switching === row.id"
            @change="(v: string | number | boolean) => toggle(row, v)"
          />
        </template>
        <template #cell-actions="{ row }">
          <el-button size="small" @click="openDetail(row)">详情 / 配置</el-button>
          <el-button
            v-if="row.source !== 'builtin'"
            size="small"
            type="danger"
            :icon="Trash2"
            @click="onUninstall(row)"
          />
        </template>
      </DataTable>
    </SectionCard>

    <el-drawer v-model="drawerOpen" title="插件详情" size="520px">
      <div v-loading="detailLoading">
        <template v-if="detail">
          <el-descriptions :column="1" border>
            <el-descriptions-item label="名称">{{ detail.name }}</el-descriptions-item>
            <el-descriptions-item label="ID">{{ detail.id }}</el-descriptions-item>
            <el-descriptions-item label="版本">{{ detail.version }}</el-descriptions-item>
            <el-descriptions-item label="作者">{{ detail.author || '—' }}</el-descriptions-item>
            <el-descriptions-item label="能力">
              {{ detail.capabilities.join('、') || '—' }}
            </el-descriptions-item>
            <el-descriptions-item label="权限清单">
              <div v-for="p in detail.permissions" :key="p">{{ p }}</div>
              <span v-if="!detail.permissions.length">—</span>
            </el-descriptions-item>
            <el-descriptions-item v-if="detail.last_error" label="最近错误">
              {{ detail.last_error }}
            </el-descriptions-item>
          </el-descriptions>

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
