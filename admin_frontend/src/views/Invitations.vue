<script setup lang="ts">
/**
 * 邀请管理：邀请记录、邀请码、推广奖励（会员天数）
 *
 * 推广奖励策略（PUT /promotion/policy）在本页的「推广奖励」卡上直接
 * 展示与编辑，与系统设置写的是同一组键。
 * 积分流水 / 手动调分 / 流水审计已随货币于 2026-11-13 下线删除。
 */
import { computed, onMounted, reactive, ref } from 'vue'
import { formatServerTime } from '@/utils/serverTime'
import { ElMessage, ElMessageBox } from 'element-plus'
import type { FormInstance, FormRules } from 'element-plus'
import {
  AlertTriangle, Coins, Download, Gift, Megaphone, Plus, QrCode, RefreshCw, Save, TrendingUp, UserPlus, Users,
} from 'lucide-vue-next'
import {
  exportInvitePromotersCsv,
  fetchInviteOverview,
  fetchInvitePromoters,
  fetchInviteRebates,
  fetchInviteTrialCodes,
  settleInviteRebates,
  updateInvitePromoter,
  updateTrialPolicy,
  type InviteOverview,
  type InvitePromoterRow,
  type InviteRebateRow,
  type InviteTrialCodeRow,
  type InviteTrialPolicy,
} from '@/api/inviteAdmin'
import { EmptyState, PageHeader, SectionCard, StatTile } from '@/components/ui'
import FilterBar from '@/components/FilterBar.vue'
import type { AppliedFilter, FilterConfig } from '@/components/FilterBar.vue'
import {
  fetchInvitations,
  fetchEconomyStats,
  type InvitationRow,
  type EconomyStats,
} from '@/api/economy'
import {
  fetchInvitationCodes,
  fetchPromotion,
  fetchUsers,
  generateInvitationCodes,
  revokeInvitationCodes,
  updateInvitationCode,
  updatePromotionPolicy,
  type InvitationCodeRow,
  type PromotionPolicy,
  type PromotionResponse,
} from '@/api/admin'
import { useAuthStore } from '@/stores/auth'
import DataTable from '@/components/DataTable.vue'
import type { DataColumn } from '@/components/DataTable.vue'
import { useTableSelection } from '@/composables/useTableSelection'
import type { RowKey } from '@/composables/useTableSelection'

const loading = ref(false)
/** 邀请记录读取失败：给出可重试的错误态，而不是假装「暂无邀请记录」 */
const invError = ref(false)
const stats = ref<EconomyStats | null>(null)
/** 四签（改版批 1）：邀请码 / 邀请记录 / 推广者 / 策略与返利（原锚点导航改为标签页） */
const activeTab = ref<'codes' | 'records' | 'promoters' | 'policy'>('codes')

// ===== 邀请记录 =====
const invitations = ref<InvitationRow[]>([])

const inviteColumns: DataColumn[] = [
  { key: 'inviter', label: '邀请人', width: 140, mobile: 'title' },
  { key: 'invitee', label: '被邀请人', width: 140 },
  { key: 'created_at', label: '时间' },
]

function scrollToFirstError() {
  requestAnimationFrame(() => {
    document.querySelector('.el-dialog .el-form-item.is-error')?.scrollIntoView({ behavior: 'smooth', block: 'center' })
  })
}

/** 用户搜索（远程）：不再要求管理员手填数据库 ID */
const userOptions = ref<{ id: number; username: string }[]>([])
const userSearching = ref(false)

async function searchUsers(keyword: string) {
  userSearching.value = true
  try {
    const res = await fetchUsers({ search: keyword || undefined, limit: 20 })
    userOptions.value = res.users.map((u) => ({ id: u.id, username: u.username }))
  } catch {
    userOptions.value = []
  } finally {
    userSearching.value = false
  }
}

const inviteTotal = computed(() => invitations.value.length)

/** 推广者下钻过滤：非空时邀请记录只看这个邀请人的（后端 inviter_id 过滤） */
const recordsInviter = ref<{ id: number; username: string } | null>(null)
const recordsTotal = ref(0)
/** 邀请记录分页（改版批 1）：后端 /economy/invitations 只有 limit、没有 offset，
 * 一次取最新 200 条，前端按 20 条一页翻；超过 200 条的在表头明示（真·服务端
 * 分页须后端补 offset 参数，不在本批前端范围内）。 */
const recordsPage = ref(1)
const RECORDS_PAGE_SIZE = 20
const pagedInvitations = computed(() =>
  invitations.value.slice(
    (recordsPage.value - 1) * RECORDS_PAGE_SIZE,
    recordsPage.value * RECORDS_PAGE_SIZE,
  ),
)
const recordsMeta = computed(() =>
  recordsTotal.value > 200
    ? `共 ${recordsTotal.value} 条 · 仅展示最新 200 条`
    : `共 ${recordsTotal.value} 条`,
)

async function loadRecords() {
  loading.value = true
  invError.value = false
  try {
    const inv = await fetchInvitations({
      limit: 200,
      inviter_id: recordsInviter.value?.id,
    }).catch(() => null)
    if (inv) {
      invitations.value = inv.records
      recordsTotal.value = inv.total ?? inv.records.length
    } else {
      invError.value = true
    }
  } finally {
    loading.value = false
  }
}

function onRecordsPageChange(p: number) {
  recordsPage.value = p
}

function clearRecordsFilter() {
  recordsInviter.value = null
  recordsPage.value = 1
  loadRecords()
}

/** 下钻过滤的 chip（FilterBar 口径）：只反映已提交的推广者过滤 */
const appliedRecordsFilters = computed<AppliedFilter[]>(() =>
  recordsInviter.value
    ? [{ key: 'inviter', label: '推广者', text: recordsInviter.value.username }]
    : [],
)

/** 邀请记录 + 经济总览：与流水的翻页 / 类型筛选无关，不随翻页重复请求 */
async function loadOverview() {
  const [, econ] = await Promise.all([
    loadRecords(),
    fetchEconomyStats().catch(() => null),
  ])
  if (econ) stats.value = econ
}

async function load() {
  await loadOverview()
}

function fmtTime(iso?: string | null) {
  return formatServerTime(iso, true) || '—'
}

// ===== 邀请码管理（v2.44.0） =====
const invLoading = ref(false)
const invCodes = ref<InvitationCodeRow[]>([])
const invSummary = ref<Record<string, number>>({})
const invStates = ref<{ value: string; label: string }[]>([])
const invKeyword = ref('')
const codesError = ref(false)
const invState = ref('')
const codesPage = ref(1)
const CODES_PAGE_SIZE = 20
const codesTotal = ref(0)

const invColumns: DataColumn[] = [
  { key: 'code', label: '邀请码', width: 130, mobile: 'title' },
  { key: 'owner_username', label: '归属', width: 120 },
  { key: 'batch', label: '批次', width: 150 },
  { key: 'use_count', label: '使用情况', width: 120 },
  { key: 'state_label', label: '状态', width: 90 },
  { key: 'expires_at', label: '有效期', width: 150 },
  { key: 'whitelist', label: '白名单', minWidth: 150 },
  // 用 actions：DataTable 会把这一列渲染到手机卡片的底部操作区，
  // 用 action 会退化成一行「标签 / 值」，按钮变得不好按
  { key: 'actions', label: '操作', width: 150 },
]

/** 按批筛选：点表里某行的批次名进入（后端 batch_id 精确匹配） */
const invBatchId = ref('')
const invBatchName = ref('')

async function loadCodes() {
  invLoading.value = true
  codesError.value = false
  try {
    const res = await fetchInvitationCodes({
      keyword: invKeyword.value || undefined,
      state: invState.value || undefined,
      batch_id: invBatchId.value || undefined,
      limit: CODES_PAGE_SIZE,
      offset: (codesPage.value - 1) * CODES_PAGE_SIZE,
    })
    invCodes.value = res.codes
    codesTotal.value = typeof res.total === 'number' ? res.total : res.codes.length
    invSummary.value = res.summary
    invStates.value = res.states
  } catch {
    /* 拦截器已提示 */
    codesError.value = true
  } finally {
    invLoading.value = false
  }
}

const usesText = (row: InvitationCodeRow) =>
  row.max_uses ? `${row.use_count} / ${row.max_uses}` : `${row.use_count} / 不限`

/**
 * 邀请码表批量作废（v2.58）
 * - 只动邀请码表这张 DataTable，邀请记录表不动
 * - 复用后端真正的批量接口 revokeInvitationCodes(ids)，一次调用，不循环
 * - isRowSelectable：已作废（is_active=false）的行不可选
 */
const selection = useTableSelection()
/** 模板 v-model 用的可写代理：嵌套 ref 在模板里不会自动解包 */
const selectedKeys = computed<RowKey[]>({
  get: () => selection.selectedKeys.value,
  set: (v) => { selection.selectedKeys.value = v },
})
const bulkRevokeBusy = ref(false)

function onCodesFilter() {
  // 筛选变化清空选择：老选择对应的行可能已不在结果里。
  // 不要在 loadCodes 内部清——批量作废后也要调 loadCodes()，在那里清会误清失败项
  selection.clear()
  codesPage.value = 1
  loadCodes()
}

function onCodesPageChange(p: number) {
  codesPage.value = p
  selection.clear()
  void loadCodes()
}

/** 点某行的批次名：只看这一批码 */
function filterByInvBatch(row: InvitationCodeRow) {
  if (!row.batch_id) return
  invBatchId.value = row.batch_id
  invBatchName.value = row.batch_name || row.batch_id.slice(0, 8)
  onCodesFilter()
}

/** v2.59 空状态"清除筛选"：清空邀请码筛选条件 */
function clearCodesFilters() {
  invKeyword.value = ''
  invState.value = ''
  invBatchId.value = ''
  invBatchName.value = ''
  onCodesFilter()
}

/**
 * FilterBar 声明式筛选配置（统一标准第 4 条）：搜索走 submit 模式——
 * 原 el-input 是 @change（回车/失焦才提交），submit 模式的回车/查询钮/清空提交与之等价；
 * 状态下拉与原 select 同选项（后端下发 states）。
 */
const invFilters = computed<FilterConfig[]>(() => [
  {
    key: 'state',
    label: '状态',
    type: 'select',
    value: invState.value,
    placeholder: '全部状态',
    options: invStates.value.map((st) => ({ label: st.label, value: st.value })),
  },
])

/** chips 只反映已提交条件：submit 模式下 invKeyword 只在提交时变化，本身即已提交值 */
const appliedInvFilters = computed<AppliedFilter[]>(() => {
  const items: AppliedFilter[] = []
  if (invKeyword.value) {
    items.push({ key: 'keyword', label: '关键词', text: invKeyword.value })
  }
  if (invState.value) {
    const st = invStates.value.find((s) => s.value === invState.value)
    items.push({ key: 'state', label: '状态', text: st?.label ?? invState.value })
  }
  if (invBatchId.value) {
    items.push({ key: 'batch', label: '批次', text: invBatchName.value })
  }
  return items
})

function onInvFilterChange(key: string, value: string) {
  if (key !== 'state') return
  invState.value = value
  onCodesFilter()
}

function removeInvFilterChip(key: string) {
  if (key === 'keyword') invKeyword.value = ''
  else if (key === 'state') invState.value = ''
  else if (key === 'batch') { invBatchId.value = ''; invBatchName.value = '' }
  else return
  onCodesFilter()
}

async function bulkRevokeCodes() {
  const ids = selection.selectedKeys.value as number[]
  if (!ids.length) return
  try {
    await ElMessageBox.confirm(
      `将作废 ${ids.length} 个邀请码？它们不能再被使用，但已产生的邀请关系不受影响。`,
      '批量作废邀请码',
      { type: 'warning', confirmButtonText: '作废', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  bulkRevokeBusy.value = true
  try {
    const res = await revokeInvitationCodes(ids)
    // 作废后行变不可选（is_active=false），留着选择无意义，全清
    selection.clear()
    ElMessage.success(res.message || `已作废 ${ids.length} 个邀请码`)
    await loadCodes()
  } catch {
    // 失败时不清空选择，保留可重试；错误由请求拦截器统一提示
  } finally {
    bulkRevokeBusy.value = false
  }
}

// --- 批量生成 ---
const genVisible = ref(false)
const genLoading = ref(false)
const genFormRef = ref<FormInstance>()
const genForm = ref({
  owner_user_id: null as number | null,
  count: 5,
  max_uses: 100,
  expires_days: 0,
  whitelist: '',
  /** 批次命名（2026-11-29 字段对齐）：整批共用 batch_id，留空 = 不命名 */
  batch_name: '',
})
/** 生成结果（改版批 1）：一次生成的结果当场给复制 + 导出，不再只弹一句成功 */
const genResultVisible = ref(false)
const genResult = ref<{ batch_id: string | null; batch_name: string | null; codes: string[] }>({
  batch_id: null,
  batch_name: null,
  codes: [],
})

async function copyText(text: string) {
  try {
    await navigator.clipboard.writeText(text)
    ElMessage.success('已复制')
  } catch {
    ElMessage.warning('浏览器不允许写入剪贴板，请手动选中复制')
  }
}

function downloadGenResult() {
  const blob = new Blob([`${genResult.value.codes.join('\n')}\n`], { type: 'text/plain;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = genResult.value.batch_name
    ? `邀请码-${genResult.value.batch_name}.txt`
    : '邀请码.txt'
  a.click()
  URL.revokeObjectURL(url)
}
const genRules: FormRules = {
  owner_user_id: [{ required: true, message: '请选择归属用户', trigger: 'change' }],
  count: [
    { required: true, message: '请输入生成数量', trigger: 'blur' },
    { type: 'number', min: 1, max: 200, message: '数量需在 1–200 之间', trigger: 'blur' },
  ],
  max_uses: [{ type: 'number', min: 0, max: 100000, message: '次数需在 0–100000 之间', trigger: 'blur' }],
  expires_days: [{ type: 'number', min: 0, max: 3650, message: '天数需在 0–3650 之间', trigger: 'blur' }],
}
const genOwner = computed(() =>
  userOptions.value.find((u) => u.id === genForm.value.owner_user_id)?.username,
)

async function openGen() {
  genForm.value = { owner_user_id: null, count: 5, max_uses: 100, expires_days: 0, whitelist: '', batch_name: '' }
  genVisible.value = true
  if (!userOptions.value.length) await searchUsers('')
}

async function handleGen() {
  try {
    await genFormRef.value?.validate()
  } catch {
    scrollToFirstError()
    return
  }
  genLoading.value = true
  try {
    const res = await generateInvitationCodes({
      owner_user_id: genForm.value.owner_user_id!,
      count: genForm.value.count,
      max_uses: genForm.value.max_uses,
      expires_days: genForm.value.expires_days,
      whitelist: genForm.value.whitelist,
      batch_name: genForm.value.batch_name || undefined,
    })
    genResult.value = {
      batch_id: res.batch_id ?? null,
      batch_name: res.batch_name ?? genForm.value.batch_name ?? null,
      codes: res.codes.map((c) => c.code),
    }
    ElMessage.success(res.message)
    genVisible.value = false
    genResultVisible.value = true
    await loadCodes()
  } catch {
    /* 拦截器已提示 */
  } finally {
    genLoading.value = false
  }
}

// --- 改单张 ---
const editVisible = ref(false)
const editLoading = ref(false)
const editFormRef = ref<FormInstance>()
const editForm = ref({ id: 0, code: '', max_uses: 100, expires_days: 0, whitelist: '', is_active: true })
const editRules: FormRules = {
  max_uses: [{ type: 'number', min: 0, max: 100000, message: '次数需在 0–100000 之间', trigger: 'blur' }],
  expires_days: [{ type: 'number', min: 0, max: 3650, message: '天数需在 0–3650 之间', trigger: 'blur' }],
}

function openEdit(row: InvitationCodeRow) {
  editForm.value = {
    id: row.id,
    code: row.code,
    max_uses: row.max_uses,
    // 有效天数按「从现在起」重算；0 = 永不过期
    expires_days: row.expires_days_left ?? 0,
    whitelist: row.whitelist.join(','),
    is_active: row.is_active,
  }
  editVisible.value = true
}

async function handleEdit() {
  try {
    await editFormRef.value?.validate()
  } catch {
    scrollToFirstError()
    return
  }
  editLoading.value = true
  try {
    const res = await updateInvitationCode(editForm.value.id, {
      max_uses: editForm.value.max_uses,
      expires_days: editForm.value.expires_days,
      whitelist: editForm.value.whitelist,
      is_active: editForm.value.is_active,
    })
    ElMessage.success('邀请码已更新')
    editVisible.value = false
    const idx = invCodes.value.findIndex((c) => c.id === res.code.id)
    if (idx >= 0) invCodes.value.splice(idx, 1, res.code)
  } catch {
    /* 拦截器已提示 */
  } finally {
    editLoading.value = false
  }
}

// --- 作废（可逆：只是把 is_active 翻成 false，行不删） ---
async function handleRevoke(rows: InvitationCodeRow[]) {
  if (!rows.length) return
  try {
    await ElMessageBox.confirm(
      `将作废 ${rows.length} 个邀请码？它们不能再被使用，但已产生的邀请关系不受影响。`,
      '作废邀请码',
      { type: 'warning', confirmButtonText: '作废', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  const res = await revokeInvitationCodes(rows.map((r) => r.id))
  ElMessage.success(res.message)
  await loadCodes()
}

// ===== 推广奖励：当前策略（可编辑）+ 发放记录台账 =====
// 策略写的是 SystemConfig 的 promotion_reward_* 四个键（PUT /promotion/policy），
// 与「系统设置 → 邀请返利」里的同名字段是同一份配置。
const auth = useAuthStore()
/** 只读角色（viewer）不能写；服务端 admin_roles 仍会自己判一次 */
const canWrite = computed(() => auth.admin?.can_write !== false)

const promo = ref<PromotionResponse | null>(null)
const promoLoading = ref(false)
const promoSaving = ref(false)

/** 编辑表单：加载后从服务端策略回填，前端不维护默认值 */
const promoForm = reactive({
  enabled: false,
  reward_type: 'days' as PromotionPolicy['reward_type'],
  days: 0,
})

function fillPromoForm(policy: PromotionPolicy) {
  promoForm.enabled = policy.enabled
  promoForm.reward_type = policy.reward_type
  promoForm.days = policy.days
}

async function loadPromotion() {
  promoLoading.value = true
  try {
    promo.value = await fetchPromotion({ limit: 100 })
    fillPromoForm(promo.value.policy)
  } catch {
    /* 拦截器已提示 */
  } finally {
    promoLoading.value = false
  }
}

const promoPolicy = computed(() => promo.value?.policy ?? null)

/** 类型标签以服务端给的为准，缺了再兜底 */
function promoTypeLabel(type: string): string {
  return promoPolicy.value?.reward_type_labels?.[type]
    ?? '有效期（天）'
}

/** 当前（已保存的）策略为什么不发：关着 / 当前档位数值为 0 */
const promoInactiveReason = computed(() => {
  const p = promoPolicy.value
  if (!p || p.active) return ''
  if (!p.enabled) return '推广奖励开关已关闭。'
  return '奖励类型为「有效期」，但天数为 0。'
})

/** 表单里的值是否和已保存的不同（没改就不让点保存） */
const promoDirty = computed(() => {
  const p = promoPolicy.value
  if (!p) return false
  return p.enabled !== promoForm.enabled
    || p.reward_type !== promoForm.reward_type
    || p.days !== promoForm.days
})

/** 按表单值预判保存后的效果，写进二次确认文案 */
function promoEffectText(): string {
  if (!promoForm.enabled) return '保存后推广奖励关闭：邀请成功不再给邀请人发推广奖励（渠道码专属奖励也不发）。'
  const value = promoForm.days
  if (value <= 0) return '保存后天数为 0：邀请成功不会给邀请人发放任何推广奖励。'
  return `保存后每成功邀请 1 人，邀请人加 ${value} 天会员有效期（归属当前服）。`
}

async function savePromotionPolicy() {
  if (!promoPolicy.value) return
  try {
    await ElMessageBox.confirm(
      `${promoEffectText()}只影响之后的邀请，已发放的记录不变。确认保存？`,
      '修改推广奖励策略',
      { type: 'warning', confirmButtonText: '确认保存', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  promoSaving.value = true
  try {
    const res = await updatePromotionPolicy({
      promotion_reward_enabled: promoForm.enabled,
      promotion_reward_type: promoForm.reward_type,
      promotion_reward_days: promoForm.days,
    })
    if (promo.value) promo.value = { ...promo.value, policy: res.policy }
    fillPromoForm(res.policy)
    ElMessage.success('推广奖励策略已保存')
  } catch {
    /* 拦截器已提示（只读角色会收到 403） */
  } finally {
    promoSaving.value = false
  }
}

function resetPromoForm() {
  if (promoPolicy.value) fillPromoForm(promoPolicy.value)
}

const promoColumns: DataColumn[] = [
  { key: 'inviter_username', label: '邀请人', width: 130, mobile: 'title' },
  { key: 'invitee_username', label: '被邀请人', width: 130 },
  { key: 'reward_type_label', label: '类型', width: 120 },
  { key: 'reward_value', label: '数值', width: 90 },
  { key: 'created_at', label: '时间' },
]

/** 邀请码状态 → 徽章配色 */
function codeBadge(state: string): string {
  if (state === 'active') return 'au-badge-green'
  if (state === 'revoked') return 'au-badge-muted'
  if (state === 'expired') return 'au-badge-rose'
  return 'badge-warn'
}

// ===== 推广者（AFF）汇总与档案（2026-11-20） =====
// 汇总口径锚定计提台账（与返利总览同源）；档案三件事：专属费率覆盖
// （只影响之后的新计提）、停用（拦新绑定 + 停新计提）、备注。
const promoters = ref<InvitePromoterRow[]>([])
const promoterTotal = ref(0)
const promoterLoading = ref(false)
const promoterError = ref(false)
const promoterSearch = ref('')
const promoterSort = ref('total_paid')
const promoterOrder = ref<'desc' | 'asc'>('desc')
const promoterPage = ref(1)
const promoterPageSize = 20
const exporting = ref(false)

const promoterColumns: DataColumn[] = [
  { key: 'username', label: '推广者', width: 130, mobile: 'title' },
  { key: 'invited_count', label: '邀请人数', width: 90 },
  { key: 'paid_invitees', label: '付费人数', width: 90 },
  { key: 'total_paid', label: '累计付费（$）', width: 120 },
  { key: 'rebate_credited', label: '已入账返利（$）', width: 125 },
  { key: 'rebate_pending', label: '待入账返利（$）', width: 125 },
  { key: 'rate', label: '生效费率', width: 140 },
  { key: 'state', label: '状态', width: 90 },
  { key: 'note', label: '备注' },
  { key: 'actions', label: '操作', width: 150 },
]

async function loadPromoters() {
  promoterLoading.value = true
  promoterError.value = false
  try {
    const res = await fetchInvitePromoters({
      search: promoterSearch.value || undefined,
      sort: promoterSort.value,
      order: promoterOrder.value,
      page: promoterPage.value,
      page_size: promoterPageSize,
    }).catch(() => null)
    if (res) {
      promoters.value = res.promoters
      promoterTotal.value = res.total
    } else {
      promoterError.value = true
    }
  } finally {
    promoterLoading.value = false
  }
}

function onPromoterQuery() {
  promoterPage.value = 1
  loadPromoters()
}

function onPromoterPage(page: number) {
  promoterPage.value = page
  loadPromoters()
}

/** 推广者筛选走 FilterBar（改版批 1 · 统一标准第 4 条）：搜索 submit 模式，
 * 排序 / 顺序是下拉；chips 只反映已提交的关键词。 */
const promoterFilterConfigs = computed<FilterConfig[]>(() => [
  {
    key: 'sort', label: '排序', type: 'select', value: promoterSort.value, placeholder: '排序',
    options: [
      { value: 'total_paid', label: '累计付费' },
      { value: 'rebate_total', label: '返利合计' },
      { value: 'invited_count', label: '邀请人数' },
      { value: 'paid_invitees', label: '付费人数' },
    ],
  },
  {
    key: 'order', label: '顺序', type: 'select', value: promoterOrder.value, placeholder: '顺序',
    options: [
      { value: 'desc', label: '从高到低' },
      { value: 'asc', label: '从低到高' },
    ],
  },
])
const appliedPromoterFilters = computed<AppliedFilter[]>(() =>
  promoterSearch.value ? [{ key: 'keyword', label: '关键词', text: promoterSearch.value }] : [],
)

function onPromoterFilterChange(key: string, value: string) {
  if (key === 'sort') promoterSort.value = value
  else if (key === 'order') promoterOrder.value = value as 'desc' | 'asc'
  else return
  onPromoterQuery()
}

function removePromoterChip(key: string) {
  if (key !== 'keyword') return
  promoterSearch.value = ''
  onPromoterQuery()
}

function clearPromoterFilters() {
  promoterSearch.value = ''
  onPromoterQuery()
}

function viewPromoterRecords(row: InvitePromoterRow) {
  recordsInviter.value = { id: row.user_id, username: row.username }
  recordsPage.value = 1
  loadRecords()
  activeTab.value = 'records'
}

async function exportPromoters() {
  exporting.value = true
  try {
    const blob = await exportInvitePromotersCsv({
      search: promoterSearch.value || undefined,
      sort: promoterSort.value,
      order: promoterOrder.value,
    })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = 'invite-promoters.csv'
    a.click()
    URL.revokeObjectURL(url)
  } catch {
    ElMessage.error('导出失败，请重试')
  } finally {
    exporting.value = false
  }
}

const promoterEditVisible = ref(false)
const promoterSaving = ref(false)
const promoterForm = reactive({
  user_id: 0,
  username: '',
  rebate_percent_override: null as number | null,
  is_disabled: false,
  note: '',
})

function openPromoterEdit(row: InvitePromoterRow) {
  promoterForm.user_id = row.user_id
  promoterForm.username = row.username
  promoterForm.rebate_percent_override = row.rebate_percent_override
  promoterForm.is_disabled = row.is_disabled
  promoterForm.note = row.note
  promoterEditVisible.value = true
}

async function savePromoter() {
  promoterSaving.value = true
  try {
    await updateInvitePromoter(promoterForm.user_id, {
      rebate_percent_override: promoterForm.rebate_percent_override,
      is_disabled: promoterForm.is_disabled,
      note: promoterForm.note,
    })
    ElMessage.success('推广者档案已保存')
    promoterEditVisible.value = false
    await loadPromoters()
  } catch {
    /* 拦截器已提示 */
  } finally {
    promoterSaving.value = false
  }
}

// ===== 返利与福利邀请总览（2026-11-14 邀请全套单） =====
// 返利比例/模式/分档阈值是钱包键，在「系统设置 → 钱包」改，本页只读展示
// 当前口径；本页能写的是福利邀请（送试用）策略与待入账返利的补入账。
const moneyOverview = ref<InviteOverview | null>(null)
const moneyRebates = ref<InviteRebateRow[]>([])
const trialCodes = ref<InviteTrialCodeRow[]>([])
const moneyLoading = ref(false)
const settling = ref(false)

const trialCodeColumns: DataColumn[] = [
  { key: 'creator_username', label: '生成人', width: 130, mobile: 'title' },
  { key: 'code', label: '福利码', width: 150 },
  { key: 'days', label: '天数', width: 70 },
  { key: 'status', label: '状态', width: 90 },
  { key: 'used_by_username', label: '使用者', width: 130 },
  { key: 'created_at', label: '生成时间', width: 160 },
  { key: 'used_at', label: '使用时间' },
]

const usdOfFen = (fen: number) =>
  Number.isInteger(fen / 100) ? String(fen / 100) : (fen / 100).toFixed(2)

const rebateConfigText = computed(() => {
  const c = moneyOverview.value?.rebate_config
  if (!c) return ''
  if (c.mode === 'tiered') {
    return `分档：每位好友累计付费前 $${usdOfFen(c.tier_threshold_fen)} 返 ${c.percent}%，超出部分返 ${c.tier_percent}%`
  }
  const cap = c.cap_fen > 0 ? `，累计上限 $${usdOfFen(c.cap_fen)}` : ''
  return `一律比例：按好友付费金额的 ${c.percent}% 返利${cap}`
})

const conversionText = computed(() => {
  const o = moneyOverview.value
  if (!o) return '—'
  return `${o.paid_invitees} 人 · ${(o.conversion_rate * 100).toFixed(1)}%`
})

const rebateColumns: DataColumn[] = [
  { key: 'inviter_username', label: '邀请人', width: 130, mobile: 'title' },
  { key: 'invitee_username', label: '好友', width: 130 },
  { key: 'paid_amount', label: '好友实付（$）', width: 110 },
  { key: 'rebate_amount', label: '返利（$）', width: 100 },
  { key: 'status', label: '状态', width: 90 },
  { key: 'created_at', label: '时间' },
]

const trialForm = reactive({ enabled: true, days: 0, monthly_limit: 2, min_paid_usd: 10 })
const trialSaving = ref(false)

function fillTrialForm(p: InviteTrialPolicy) {
  trialForm.enabled = p.enabled
  trialForm.days = p.days
  trialForm.monthly_limit = p.monthly_limit
  trialForm.min_paid_usd = p.min_paid_fen / 100
}

const trialDirty = computed(() => {
  const p = moneyOverview.value?.trial_policy
  if (!p) return false
  return p.enabled !== trialForm.enabled
    || p.days !== trialForm.days
    || p.monthly_limit !== trialForm.monthly_limit
    || Math.round(trialForm.min_paid_usd * 100) !== p.min_paid_fen
})

async function loadInviteMoney() {
  moneyLoading.value = true
  try {
    const [ov, reb, tc] = await Promise.all([
      fetchInviteOverview().catch(() => null),
      fetchInviteRebates({ limit: 50 }).catch(() => null),
      fetchInviteTrialCodes({ limit: 100 }).catch(() => null),
    ])
    if (ov) {
      moneyOverview.value = ov
      fillTrialForm(ov.trial_policy)
    }
    if (reb) moneyRebates.value = reb.rebates
    if (tc) trialCodes.value = tc.codes
  } finally {
    moneyLoading.value = false
  }
}

async function settleRebates() {
  const pending = moneyOverview.value?.rebate.pending_count ?? 0
  try {
    await ElMessageBox.confirm(
      `把 ${pending} 笔待入账返利补进邀请人的钱包余额？钱包未就绪时补入账笔数为 0，不会丢账。`,
      '补入账返利',
      { type: 'warning', confirmButtonText: '补入账', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  settling.value = true
  try {
    const res = await settleInviteRebates()
    ElMessage.success(`已补入账 ${res.settled} 笔，剩余待入账 ${res.pending_remaining} 笔`)
    await loadInviteMoney()
  } catch {
    /* 拦截器已提示 */
  } finally {
    settling.value = false
  }
}

async function saveTrialPolicy() {
  const effect = !trialForm.enabled || trialForm.days <= 0 || trialForm.monthly_limit <= 0
    ? '保存后福利邀请不实际发放试用。'
    : `保存后邀请人可生成 ${trialForm.days} 天试用的福利码，每位邀请人每月 ${trialForm.monthly_limit} 次，资格门槛为累计付费 $${trialForm.min_paid_usd}。`
  try {
    await ElMessageBox.confirm(
      `${effect}只影响之后新生成的码，已发出的码按生成时快照兑现。确认保存？`,
      '修改福利邀请策略',
      { type: 'warning', confirmButtonText: '确认保存', cancelButtonText: '取消' },
    )
  } catch {
    return
  }
  trialSaving.value = true
  try {
    const res = await updateTrialPolicy({
      invite_trial_enabled: trialForm.enabled,
      invite_trial_days: trialForm.days,
      invite_welfare_monthly_limit: trialForm.monthly_limit,
      invite_welfare_min_paid_fen: Math.round(trialForm.min_paid_usd * 100),
    })
    if (moneyOverview.value) {
      moneyOverview.value = { ...moneyOverview.value, trial_policy: res.policy }
    }
    fillTrialForm(res.policy)
    ElMessage.success('福利邀请策略已保存')
  } catch {
    /* 拦截器已提示 */
  } finally {
    trialSaving.value = false
  }
}

function reloadAll() {
  load()
  loadCodes()
  loadPromotion()
  loadInviteMoney()
  loadPromoters()
}

onMounted(reloadAll)
</script>

<template>
  <div class="admin-page invite-page">
    <PageHeader
      eyebrow="经营"
      title="邀请管理"
      description="邀请码的生成与台账、邀请记录、推广奖励（会员天数）都在这。"
    >
      <template #actions>
        <el-button :icon="RefreshCw" :loading="loading" @click="reloadAll">刷新</el-button>
      </template>
    </PageHeader>

    <section class="stat-row" aria-label="邀请概况">
      <StatTile label="累计邀请关系" :value="stats?.invitations ?? '—'" :icon="UserPlus" />
      <StatTile label="本页邀请记录" :value="inviteTotal" :icon="Gift" hint="最新 200 条" />
      <StatTile label="已付费好友" :value="conversionText" :icon="TrendingUp" hint="付费转化（人数 · 比例）" />
      <StatTile label="返利已入账" :value="moneyOverview ? `$${moneyOverview.rebate.credited}` : '—'" :icon="Coins" />
      <StatTile
        label="返利待入账"
        :value="moneyOverview ? `$${moneyOverview.rebate.pending}` : '—'"
        :icon="Coins"
        :hint="moneyOverview ? `${moneyOverview.rebate.pending_count} 笔待入账` : undefined"
      />
    </section>

    <!-- 四签（改版批 1）：邀请码 / 邀请记录 / 推广者 / 策略与返利（原锚点导航改为标签页） -->
    <el-tabs v-model="activeTab">
      <el-tab-pane label="邀请码" name="codes">
    <!-- 邀请码管理（v2.44.0）：筛选在左、批量生成在右 -->
    <SectionCard
      title="邀请码"
      :icon="QrCode"
      :meta="`共 ${invSummary.total ?? 0} 张 · 可用 ${invSummary.active ?? 0} · 已用 ${invSummary.uses ?? 0} 次`"
      description="管理员维度发的渠道码，用户自己那张码（个人中心 → 邀请）不受影响。次数 0 = 不限，无有效期 = 永不过期，白名单留空 = 谁都能用。"
      flush
    >
      <div class="view-toolbar">
        <FilterBar
          class="fb-grow"
          :search="{
            value: invKeyword,
            placeholder: '搜邀请码',
            mode: 'submit',
          }"
          :filters="invFilters"
          :applied-filters="appliedInvFilters"
          :loading="invLoading"
          @update:search="invKeyword = $event"
          @search-submit="onCodesFilter"
          @query="onCodesFilter"
          @filter-change="onInvFilterChange"
          @remove-chip="removeInvFilterChip"
          @clear="clearCodesFilters"
        />
        <div class="view-toolbar__actions">
          <!-- 本页唯一关键 CTA（改版批 0）：48px 彩虹环 -->
          <el-button type="primary" size="large" class="ax-key-cta" :icon="Plus" @click="openGen">批量生成</el-button>
        </div>
      </div>

      <EmptyState v-if="codesError && !invCodes.length" :icon="AlertTriangle" title="邀请码加载失败" compact>
        <template #actions><el-button size="small" :loading="invLoading" @click="loadCodes">重试</el-button></template>
      </EmptyState>
      <DataTable
        v-else
        class="flush-table"
        :rows="invCodes"
        :columns="invColumns"
        :loading="invLoading"
        empty="还没有邀请码"
        empty-description="点「批量生成」给渠道或内测发一批。"
        :has-active-filters="!!(invKeyword || invState)"
        selectable
        v-model:selectedKeys="selectedKeys"
        :is-row-selectable="(row: InvitationCodeRow) => row.is_active"
        :pagination="{ total: codesTotal, page: codesPage, pageSize: CODES_PAGE_SIZE }"
        @page-change="onCodesPageChange"
        @clear-filters="clearCodesFilters"
      >
        <template #bulk-bar>
          <el-button type="danger" plain size="small" :loading="bulkRevokeBusy" @click="bulkRevokeCodes">批量作废</el-button>
        </template>
        <template #cell-code="{ row }">
          <span class="inv-code mono">{{ row.code }}</span>
        </template>
        <template #cell-owner_username="{ row }">
          <span class="user-name">{{ row.owner_username }}</span>
        </template>
        <template #cell-batch="{ row }">
          <button
            v-if="row.batch_id"
            type="button"
            class="batch-link"
            title="只看这一批"
            @click="filterByInvBatch(row)"
          >
            {{ row.batch_name || row.batch_id.slice(0, 8) }}
          </button>
          <span v-else class="faint">—</span>
        </template>
        <template #cell-use_count="{ row }"><span class="num">{{ usesText(row) }}</span></template>
        <template #cell-state_label="{ row }">
          <span class="au-badge" :class="codeBadge(row.state)">{{ row.state_label }}</span>
        </template>
        <template #cell-expires_at="{ row }">
          <span v-if="!row.expires_at" class="faint">永久</span>
          <span v-else class="num">{{ fmtTime(row.expires_at) }}</span>
        </template>
        <template #cell-whitelist="{ row }">
          <span v-if="!row.whitelist.length" class="faint">不限</span>
          <span v-else>{{ row.whitelist.join('、') }}</span>
        </template>
        <template #cell-actions="{ row }">
          <div class="row-actions">
            <el-button size="small" @click="openEdit(row)">编辑</el-button>
            <el-button v-if="row.is_active" size="small" type="danger" plain @click="handleRevoke([row])">作废</el-button>
          </div>
        </template>
      </DataTable>
    </SectionCard>
      </el-tab-pane>

      <el-tab-pane label="邀请记录" name="records">
    <!-- 邀请记录 -->
      <SectionCard title="邀请记录" :icon="UserPlus" :meta="recordsMeta" flush>
        <!-- 下钻过滤走 FilterBar 的 chip（改版批 1）：推广者页「明细」点过来时只看他 -->
        <div v-if="recordsInviter" class="view-toolbar">
          <FilterBar
            :applied-filters="appliedRecordsFilters"
            :show-count="true"
            :count="recordsTotal"
            count-label="条"
            @remove-chip="clearRecordsFilter"
            @clear="clearRecordsFilter"
          />
        </div>
        <EmptyState v-if="invError && !invitations.length" :icon="AlertTriangle" title="邀请记录加载失败" compact>
          <template #actions><el-button size="small" :loading="loading" @click="loadOverview">重试</el-button></template>
        </EmptyState>
        <DataTable
          v-else
          class="flush-table"
          :rows="pagedInvitations"
          :columns="inviteColumns"
          :loading="loading"
          empty="暂无邀请记录"
          :pagination="{ total: invitations.length, page: recordsPage, pageSize: RECORDS_PAGE_SIZE }"
          @page-change="onRecordsPageChange"
        >
          <template #cell-inviter="{ row }">
            <span class="user-name">{{ row.inviter }}</span>
          </template>
          <template #cell-invitee="{ row }">{{ row.invitee }}</template>
          <template #cell-created_at="{ row }"><span class="num">{{ fmtTime(row.created_at) }}</span></template>
          <template #empty>
            <EmptyState compact :icon="UserPlus" title="暂无邀请记录" description="用户通过邀请码注册后会记在这里。" />
          </template>
        </DataTable>
      </SectionCard>
      </el-tab-pane>

      <el-tab-pane label="推广者" name="promoters">
    <!-- 推广者（AFF）汇总：按邀请人聚合 + 专属费率 / 停用 / 备注档案 -->
    <SectionCard
      title="推广者（AFF）"
      :icon="Users"
      :meta="`共 ${promoterTotal} 人`"
      description="按邀请人汇总对账：累计付费与返利锚定计提台账（已撤回的不计），与上方总览同源。专属费率只影响保存之后的新计提；停用后邀请码不再接受新绑定、付费不再计提，已入账不追回。"
      flush
    >
      <div class="view-toolbar">
        <!-- 筛选走 FilterBar（改版批 1）：搜索 submit 模式，排序 / 顺序是下拉 -->
        <FilterBar
          class="fb-grow"
          :search="{
            value: promoterSearch,
            placeholder: '搜推广者用户名',
            mode: 'submit',
          }"
          :filters="promoterFilterConfigs"
          :applied-filters="appliedPromoterFilters"
          :loading="promoterLoading"
          @update:search="promoterSearch = $event"
          @search-submit="onPromoterQuery"
          @query="onPromoterQuery"
          @filter-change="onPromoterFilterChange"
          @remove-chip="removePromoterChip"
          @clear="clearPromoterFilters"
        />
        <div class="view-toolbar__actions">
          <el-button :icon="Download" :loading="exporting" @click="exportPromoters">导出 CSV</el-button>
        </div>
      </div>

      <EmptyState v-if="promoterError && !promoters.length" :icon="AlertTriangle" title="推广者汇总加载失败" compact>
        <template #actions><el-button size="small" :loading="promoterLoading" @click="loadPromoters">重试</el-button></template>
      </EmptyState>
      <DataTable
        v-else
        class="flush-table"
        :rows="promoters"
        :columns="promoterColumns"
        :loading="promoterLoading"
        empty="还没有推广者"
        empty-description="有人通过邀请码拉来新用户，或管理员给用户建了推广者档案，就会出现在这里。"
        :pagination="{ page: promoterPage, pageSize: promoterPageSize, total: promoterTotal }"
        @page-change="onPromoterPage"
      >
        <template #cell-username="{ row }">
          <span class="user-name">{{ row.username }}</span>
        </template>
        <template #cell-invited_count="{ row }"><span class="num">{{ row.invited_count }}</span></template>
        <template #cell-paid_invitees="{ row }"><span class="num">{{ row.paid_invitees }}</span></template>
        <template #cell-total_paid="{ row }"><span class="num">{{ row.total_paid }}</span></template>
        <template #cell-rebate_credited="{ row }"><span class="amt-in">{{ row.rebate_credited }}</span></template>
        <template #cell-rebate_pending="{ row }"><span class="num">{{ row.rebate_pending }}</span></template>
        <template #cell-rate="{ row }">
          <span class="num">{{ row.rate_percent }}%</span>
          <span class="au-badge" :class="row.rate_source === 'promoter' ? 'au-badge-info' : 'au-badge-muted'">
            {{ row.rate_source === 'promoter' ? '专属' : '全局' }}
          </span>
          <span v-if="row.rate_source === 'global' && row.rate_mode === 'tiered'" class="faint">分档</span>
        </template>
        <template #cell-state="{ row }">
          <span class="au-badge" :class="row.is_disabled ? 'au-badge-rose' : 'au-badge-green'">
            {{ row.is_disabled ? '已停用' : '正常' }}
          </span>
        </template>
        <template #cell-note="{ row }">
          <span v-if="row.note">{{ row.note }}</span>
          <span v-else class="faint">—</span>
        </template>
        <template #cell-actions="{ row }">
          <div class="row-actions">
            <el-button size="small" @click="viewPromoterRecords(row)">明细</el-button>
            <el-button size="small" :disabled="!canWrite" @click="openPromoterEdit(row)">编辑</el-button>
          </div>
        </template>
      </DataTable>
    </SectionCard>

      </el-tab-pane>

      <el-tab-pane label="策略与返利" name="policy">
    <!-- 推广奖励：当前策略（可编辑，PUT /promotion/policy）+ 发放记录台账 -->
    <SectionCard
      title="推广奖励"
      :icon="Megaphone"
      description="邀请成功后给邀请人的那一笔（会员天数），全走配置。出厂开关为开、天数为 0，所以不改数值就不会发。"
      flush
    >
      <!-- 保存按钮组在卡头右（改版批 1）：不再沉在卡底 -->
      <template v-if="promoPolicy" #actions>
        <el-button :disabled="!promoDirty || promoSaving" @click="resetPromoForm">撤销修改</el-button>
        <el-button
          type="primary"
          :icon="Save"
          :loading="promoSaving"
          :disabled="!canWrite || !promoDirty"
          @click="savePromotionPolicy"
        >
          保存策略
        </el-button>
      </template>

      <EmptyState
        v-if="!promo && !promoLoading"
        :icon="AlertTriangle"
        title="推广奖励配置加载失败"
        compact
      >
        <template #actions><el-button size="small" @click="loadPromotion">重试</el-button></template>
      </EmptyState>

      <template v-else>
        <div v-if="promoPolicy" class="promo-policy">
          <el-alert
            v-if="!promoPolicy.active"
            type="warning"
            show-icon
            :closable="false"
            class="promo-zero-alert"
            title="当前邀请成功不会发放任何奖励"
          >
            <template #default>
              {{ promoInactiveReason }}需要发奖请在下方填写天数并保存。
            </template>
          </el-alert>
          <div v-else class="promo-active-line">
            <span class="au-badge au-badge-green">生效中</span>
            <span>
              每成功邀请 1 人，邀请人得
              <strong class="num">
                {{ `${promoPolicy.days} 天会员有效期` }}
              </strong>
            </span>
          </div>

          <el-form label-position="top" class="promo-form" :disabled="!canWrite || promoSaving" @submit.prevent>
            <el-form-item label="推广奖励开关">
              <el-switch v-model="promoForm.enabled" active-text="开启" inactive-text="关闭" />
            </el-form-item>
            <el-form-item label="奖励类型">
              <el-radio-group v-model="promoForm.reward_type">
                <el-radio-button
                  v-for="type in promoPolicy.reward_types"
                  :key="type"
                  :value="type"
                >
                  {{ promoTypeLabel(type) }}
                </el-radio-button>
              </el-radio-group>
            </el-form-item>
            <el-form-item label="有效期天数（类型为「有效期」时生效，0 = 不发）">
              <el-input-number
                v-model="promoForm.days"
                :min="0"
                :max="3650"
                :precision="0"
                aria-label="推广奖励有效期天数"
              />
              <span class="field-suffix">天</span>
            </el-form-item>
          </el-form>
          <p class="promo-hint-line">
            <span v-if="!canWrite">当前账号是只读角色，只能查看。</span>
            <span v-else>保存前会再确认一次；只影响之后的邀请。</span>
          </p>
        </div>

        <DataTable
          class="flush-table"
          :rows="promo?.rewards || []"
          :columns="promoColumns"
          :loading="promoLoading"
          empty="还没有推广奖励记录"
          empty-description="策略生效后，有人通过邀请注册成功，奖励记录会出现在这里。"
        >
          <template #cell-inviter_username="{ row }">
            <span class="user-name">{{ row.inviter_username || '—' }}</span>
          </template>
          <template #cell-invitee_username="{ row }">{{ row.invitee_username }}</template>
          <template #cell-reward_type_label="{ row }">
            <span class="au-badge au-badge-info">{{ row.reward_type_label }}</span>
          </template>
          <template #cell-reward_value="{ row }">
            <span class="amt-in">+{{ row.reward_value }}</span>
          </template>
          <template #cell-created_at="{ row }"><span class="num">{{ fmtTime(row.created_at) }}</span></template>
          <template #empty>
            <EmptyState
              compact
              :icon="Megaphone"
              title="还没有推广奖励记录"
              description="策略生效（开关开且数值大于 0）后，邀请成功发出的奖励会记在这里。"
            />
          </template>
        </DataTable>
      </template>
    </SectionCard>

    <!-- 返利与福利邀请（2026-11-14）：返利总览 + 明细 + 补入账 + 送试用策略 -->
    <SectionCard
      title="返利与福利邀请"
      :icon="Coins"
      :meta="moneyOverview ? `已送出试用 ${moneyOverview.trial_grants} 次` : undefined"
      description="返利只挂好友的真实付费：好友付费后按当前口径计提，进邀请人钱包余额。返利比例 / 模式 / 分档阈值在「系统设置 → 钱包」里改；这里管福利邀请（送好友试用）的策略与待入账返利的补入账。"
      flush
    >
      <!-- 保存按钮组在卡头右（改版批 1）：不再沉在卡底 -->
      <template v-if="moneyOverview" #actions>
        <el-button
          v-if="(moneyOverview?.rebate.pending_count ?? 0) > 0"
          :loading="settling"
          :disabled="!canWrite"
          @click="settleRebates"
        >
          补入账待入账返利（{{ moneyOverview?.rebate.pending_count }} 笔）
        </el-button>
        <el-button
          type="primary"
          :icon="Save"
          :loading="trialSaving"
          :disabled="!canWrite || !trialDirty"
          @click="saveTrialPolicy"
        >
          保存福利策略
        </el-button>
      </template>
      <div class="promo-policy">
        <div v-if="moneyOverview" class="promo-active-line">
          <span class="au-badge au-badge-info">当前返利口径</span>
          <span>{{ rebateConfigText }}</span>
        </div>
        <el-alert
          v-if="moneyOverview?.burst_alerts.length"
          type="warning"
          show-icon
          :closable="false"
          :title="`异常聚集提示（${moneyOverview.burst_rule}，仅提示、需人工核查）`"
        >
          <template #default>
            <span v-for="(a, i) in moneyOverview.burst_alerts" :key="a.inviter_id">
              {{ a.inviter_username }}（近 7 天 {{ a.invited_7d }} 人）{{ i < moneyOverview.burst_alerts.length - 1 ? '；' : '' }}
            </span>
          </template>
        </el-alert>

        <el-form label-position="top" class="promo-form" :disabled="!canWrite || trialSaving" @submit.prevent>
          <el-form-item label="福利邀请开关">
            <el-switch v-model="trialForm.enabled" active-text="开启" inactive-text="关闭" />
          </el-form-item>
          <el-form-item label="好友试用天数（0 = 不发）">
            <el-input-number v-model="trialForm.days" :min="0" :max="3650" :precision="0" aria-label="福利邀请试用天数" />
            <span class="field-suffix">天</span>
          </el-form-item>
          <el-form-item label="每月可送次数（0 = 关闭）">
            <el-input-number v-model="trialForm.monthly_limit" :min="0" :max="1000" :precision="0" aria-label="福利邀请每月次数" />
            <span class="field-suffix">次/人</span>
          </el-form-item>
          <el-form-item label="邀请人资格门槛（累计付费）">
            <el-input-number v-model="trialForm.min_paid_usd" :min="0" :max="1000000" :precision="2" aria-label="福利邀请资格门槛" />
            <span class="field-suffix">美元</span>
          </el-form-item>
        </el-form>
        <p class="promo-hint-line">
          <span v-if="!canWrite">当前账号是只读角色，只能查看。</span>
          <span v-else>福利邀请 = 送好友试用（体验权益）；注册本身不发任何可变现奖励。</span>
        </p>
      </div>

      <DataTable
        class="flush-table"
        :rows="moneyRebates"
        :columns="rebateColumns"
        :loading="moneyLoading"
        empty="还没有返利记录"
        empty-description="好友付费后，返利计提会出现在这里。"
      >
        <template #cell-inviter_username="{ row }">
          <span class="user-name">{{ row.inviter_username }}</span>
        </template>
        <template #cell-invitee_username="{ row }">{{ row.invitee_username }}</template>
        <template #cell-paid_amount="{ row }"><span class="num">{{ row.paid_amount }}</span></template>
        <template #cell-rebate_amount="{ row }"><span class="amt-in">+{{ row.rebate_amount }}</span></template>
        <template #cell-status="{ row }">
          <span class="au-badge" :class="row.status === 'credited' ? 'au-badge-green' : 'badge-warn'">
            {{ row.status === 'credited' ? '已入账' : '待入账' }}
          </span>
        </template>
        <template #cell-created_at="{ row }"><span class="num">{{ fmtTime(row.created_at) }}</span></template>
      </DataTable>

      <!-- 福利试用码（2026-11-15 生成码机制）：只读列表，处置口径未定不给动作 -->
      <div class="promo-policy">
        <div class="promo-active-line">
          <span class="au-badge au-badge-info">福利试用码</span>
          <span>邀请人主动生成、好友凭码领取；生成即占当月次数，过期不返还。本列表只读。</span>
        </div>
      </div>
      <DataTable
        class="flush-table"
        :rows="trialCodes"
        :columns="trialCodeColumns"
        :loading="moneyLoading"
        empty="还没有福利试用码"
        empty-description="用户在福利邀请页生成试用码后会出现在这里。"
      >
        <template #cell-creator_username="{ row }">
          <span class="user-name">{{ row.creator_username }}</span>
        </template>
        <template #cell-code="{ row }"><span class="num">{{ row.code }}</span></template>
        <template #cell-days="{ row }"><span class="num">{{ row.days }} 天</span></template>
        <template #cell-status="{ row }">
          <span
            class="au-badge"
            :class="row.status === 'used' ? 'au-badge-green' : row.status === 'expired' ? 'au-badge-rose' : 'badge-warn'"
          >
            {{ row.status === 'used' ? '已使用' : row.status === 'expired' ? '已过期' : '待使用' }}
          </span>
        </template>
        <template #cell-used_by_username="{ row }">{{ row.used_by_username || '—' }}</template>
        <template #cell-created_at="{ row }"><span class="num">{{ fmtTime(row.created_at) }}</span></template>
        <template #cell-used_at="{ row }"><span class="num">{{ row.used_at ? fmtTime(row.used_at) : '—' }}</span></template>
      </DataTable>
    </SectionCard>
      </el-tab-pane>
    </el-tabs>

    <!-- 批量生成邀请码 -->
    <el-dialog v-model="genVisible" title="批量生成邀请码" width="min(460px, 92vw)">
      <el-form ref="genFormRef" :model="genForm" :rules="genRules" label-position="top">
        <el-form-item label="归属用户" prop="owner_user_id">
          <el-select
            v-model="genForm.owner_user_id"
            filterable
            remote
            reserve-keyword
            :remote-method="searchUsers"
            :loading="userSearching"
            placeholder="搜索用户名（这些码都算他的邀请）"
            style="width: 100%"
          >
            <el-option v-for="u in userOptions" :key="u.id" :label="u.username" :value="u.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="生成数量" prop="count">
          <el-input-number v-model="genForm.count" :min="1" :max="200" style="width: 100%" />
          <div class="form-hint">1–200 张，同一规格，每张码不同</div>
        </el-form-item>
        <el-form-item label="每码可用次数" prop="max_uses">
          <el-input-number v-model="genForm.max_uses" :min="0" :max="100000" style="width: 100%" />
          <div class="form-hint">0 = 不限次数</div>
        </el-form-item>
        <el-form-item label="有效天数" prop="expires_days">
          <el-input-number v-model="genForm.expires_days" :min="0" :max="3650" style="width: 100%" />
          <div class="form-hint">0 = 永不过期；从生成那一刻开始算</div>
        </el-form-item>
        <el-form-item label="白名单（可选）">
          <el-input v-model="genForm.whitelist" placeholder="留空 = 谁都能用；多个用户名用逗号分隔"
                    type="textarea" :rows="2" />
          <div class="form-hint">填了就只有这些人能拿这个码注册（内测码 / 渠道码）</div>
        </el-form-item>
        <el-form-item label="批次命名（可选）">
          <el-input v-model="genForm.batch_name" placeholder="如：2026 秋季渠道" maxlength="100" />
          <div class="form-hint">整批共用一个批次名，方便之后按批筛选、停用与导出；留空 = 不命名</div>
        </el-form-item>
        <div v-if="genOwner" class="adjust-preview">将为「{{ genOwner }}」生成 {{ genForm.count }} 个邀请码</div>
      </el-form>
      <template #footer>
        <el-button @click="genVisible = false">取消</el-button>
        <el-button type="primary" :loading="genLoading" @click="handleGen">生成</el-button>
      </template>
    </el-dialog>

    <!-- 生成结果（改版批 1）：当场给复制 + 导出，不再只弹一句成功 -->
    <el-dialog v-model="genResultVisible" title="生成结果（点击复制）" width="min(460px, 92vw)">
      <p v-if="genResult.batch_name" class="gen-batch-line">
        批次「{{ genResult.batch_name }}」· 共 {{ genResult.codes.length }} 张
      </p>
      <p v-else class="gen-batch-line">共 {{ genResult.codes.length }} 张</p>
      <div class="gen-list">
        <button v-for="c in genResult.codes" :key="c" class="gen-code" @click="copyText(c)">
          {{ c }}
        </button>
      </div>
      <template #footer>
        <el-button @click="copyText(genResult.codes.join('\n'))">复制全部</el-button>
        <el-button @click="downloadGenResult">导出本批</el-button>
        <el-button type="primary" @click="genResultVisible = false">完成</el-button>
      </template>
    </el-dialog>

    <!-- 改单张邀请码 -->
    <el-dialog v-model="editVisible" :title="`编辑邀请码 ${editForm.code}`" width="min(460px, 92vw)">
      <el-form ref="editFormRef" :model="editForm" :rules="editRules" label-position="top">
        <el-form-item label="每码可用次数" prop="max_uses">
          <el-input-number v-model="editForm.max_uses" :min="0" :max="100000" style="width: 100%" />
          <div class="form-hint">0 = 不限次数</div>
        </el-form-item>
        <el-form-item label="有效天数（从现在起）" prop="expires_days">
          <el-input-number v-model="editForm.expires_days" :min="0" :max="3650" style="width: 100%" />
          <div class="form-hint">0 = 永不过期</div>
        </el-form-item>
        <el-form-item label="白名单">
          <el-input v-model="editForm.whitelist" placeholder="留空 = 不限；多个用户名用逗号分隔"
                    type="textarea" :rows="2" />
        </el-form-item>
        <el-form-item label="状态">
          <el-switch v-model="editForm.is_active" active-text="可用" inactive-text="已作废" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="editVisible = false">取消</el-button>
        <el-button type="primary" :loading="editLoading" @click="handleEdit">保存</el-button>
      </template>
    </el-dialog>

    <!-- 推广者档案：专属费率 / 停用 / 备注 -->
    <el-dialog v-model="promoterEditVisible" :title="`推广者设置 · ${promoterForm.username}`" width="min(460px, 92vw)">
      <el-form label-position="top" :disabled="!canWrite || promoterSaving" @submit.prevent>
        <el-form-item label="专属返利比例（%）">
          <el-input-number
            v-model="promoterForm.rebate_percent_override"
            :min="0"
            :max="100"
            :precision="0"
            style="width: 100%"
            placeholder="留空 = 走全局"
          />
          <div class="form-hint">留空走全局口径；填了之后，他的新计提整笔按这个比例算（返利封顶等其他规则不变），已入账返利不受影响。</div>
        </el-form-item>
        <el-form-item label="停用">
          <el-switch v-model="promoterForm.is_disabled" active-text="已停用" inactive-text="正常" />
          <div class="form-hint">停用后：他的邀请码不再接受新注册绑定，被邀请人之后的付费也不再给他计提返利；已入账不追回，可随时恢复。</div>
        </el-form-item>
        <el-form-item label="备注">
          <el-input
            v-model="promoterForm.note"
            type="textarea"
            :rows="3"
            maxlength="1000"
            placeholder="如：渠道合作、联系方式、结算约定"
          />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="promoterEditVisible = false">取消</el-button>
        <el-button type="primary" :loading="promoterSaving" :disabled="!canWrite" @click="savePromoter">保存</el-button>
      </template>
    </el-dialog>

  </div>
</template>

<style scoped>
/* 统计格：窄格 200px（改版批 0 · 盘点 4.8） */
.stat-row {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 12px;
}

/* ---------- 工具条：筛选在左、动作在右 ---------- */
.view-toolbar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px 12px;
  flex-wrap: wrap;
  padding: 4px 20px 14px;
  border-bottom: 1px solid var(--au-border);
}

.view-toolbar .fb-grow { flex: 1 1 auto; min-width: 0; }
.view-toolbar__actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }

.flush-table :deep(.dt-cards) { padding: 12px 12px 8px; }
.card-pager { display: flex; justify-content: flex-end; flex-wrap: wrap; row-gap: 8px; }

/* ---------- 单元格 ---------- */
.user-name { font-weight: 600; color: var(--au-text); }
.num { font-variant-numeric: tabular-nums; }
.faint { color: var(--au-text-4); }
.amt-in { color: var(--au-success); font-weight: 600; font-variant-numeric: tabular-nums; }
.amt-out { color: var(--au-danger); font-weight: 600; font-variant-numeric: tabular-nums; }
.inv-code { font-size: var(--ax-fs-aux); color: var(--au-text); letter-spacing: 0.04em; }
.row-actions { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.badge-warn { background: var(--au-warning-soft); color: var(--au-warning); border-color: var(--au-warning-border); }

.field-suffix { font-size: var(--ax-fs-aux-sm); color: var(--au-text-3); }

/* ---------- 推广奖励策略 ---------- */
.promo-policy {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 4px 20px 16px;
  border-bottom: 1px solid var(--au-border);
}
.promo-active-line { display: flex; align-items: center; gap: 10px; font-size: var(--ax-fs-aux); color: var(--au-text-2); }
.promo-form {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 0 16px;
}
.promo-form :deep(.el-form-item__content) { gap: 8px; flex-wrap: nowrap; }
/* 策略提示行（改版批 1）：保存按钮已上移到卡头右，这里只留一行提示 */
.promo-hint-line { margin: 0; font-size: var(--ax-fs-aux-sm); color: var(--au-text-3); }

/* 批次名：点一下只看这一批 */
.batch-link {
  padding: 0;
  border: none;
  background: none;
  color: var(--au-primary);
  font: inherit;
  cursor: pointer;
  text-align: left;
  overflow-wrap: anywhere;
}
.batch-link:hover { text-decoration: underline; }

/* 生成结果列表（与 MemberCodes 同配方） */
.gen-batch-line { margin: 0 0 12px; font-size: var(--ax-fs-aux-sm); color: var(--au-text-3); }
.gen-list { display: flex; flex-direction: column; gap: 6px; max-height: 320px; overflow-y: auto; }
.gen-code {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 12px;
  border: 1px solid var(--au-border);
  border-radius: var(--au-r-md);
  background: var(--au-surface-2);
  color: var(--au-text);
  font-family: ui-monospace, monospace;
  font-size: var(--ax-fs-aux);
  text-align: left;
  cursor: pointer;
}
.gen-code:hover { border-color: var(--au-primary-border); }

/* ---------- 对话框 ---------- */
.adjust-preview {
  padding: 10px 12px;
  border-radius: var(--au-r-md);
  background: var(--au-primary-soft);
  border: 1px solid var(--au-primary-border);
  color: var(--au-primary);
  font-size: var(--ax-fs-aux-sm);
}

@media (max-width: 768px) {
  .view-toolbar { padding: 2px 16px 12px; }
  .view-toolbar__actions { width: 100%; }
  .view-toolbar__actions > .el-button { flex: 1; }
  .card-pager { justify-content: center; }
  .promo-policy { padding: 2px 16px 14px; }
}
</style>
