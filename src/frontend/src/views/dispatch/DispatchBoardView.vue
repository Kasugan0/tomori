<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { Message } from '@arco-design/web-vue'
import { confirmAction } from '@/shared/confirm'
import { getDispatchCandidatesApi } from '@/api/dispatches'
import { triggerSlaScanApi } from '@/api/operations'
import PriorityTag from '@/components/PriorityTag.vue'
import StatusTag from '@/components/StatusTag.vue'
import TicketOperationRecovery from '@/components/TicketOperationRecovery.vue'
import { useTicketActions } from '@/features/tickets/actions'
import { apiClient, isApiError } from '@/shared/api'
import { fetchAllPages } from '@/shared/pagination'
import {
  FAULT_TYPE_LABELS,
  getNotEligibleReasonText,
  PRIORITY_META,
  TICKET_STATUS_META,
} from '@/shared/enums'
import {
  formatConfidence,
  formatDateTime,
  formatOverdueDuration,
  formatRepairDeadline,
  formatResponseDeadline,
} from '@/shared/format'
import type {
  DispatchCandidateItem,
  DispatchCandidatesResponseOut,
  FaultTicketDetailOut,
  FaultTicketOut,
  PaginatedResponse,
  PriorityCode,
  SlaScanResponseOut,
  TicketStatus,
} from '@/shared/types'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useMetadataStore } from '@/stores/metadata'
import { useTicketsStore } from '@/stores/tickets'
import { useAuthStore } from '@/stores/auth'

const QUEUE_STATUSES: ReadonlyArray<TicketStatus> = [
  'PENDING_DISPATCH',
  'REWORK_PENDING_DISPATCH',
  'DISPATCHED',
  'IN_REPAIR',
  'MANUAL_REVIEW',
]

const STATUS_TIER: Record<TicketStatus, number> = {
  REWORK_PENDING_DISPATCH: 0,
  PENDING_DISPATCH: 1,
  MANUAL_REVIEW: 2,
  DISPATCHED: 3,
  IN_REPAIR: 4,
  AI_CANDIDATE_PENDING: 5,
  PENDING_ACCEPTANCE: 6,
  CLOSED: 7,
  CANCELLED: 8,
}

const INTENT_LABELS = {
  dispatch: '派工',
  reassign: '改派',
  acceptance: '验收',
  regrade: '调级',
  reviewResolve: '人工复核裁决',
  confirm: '确认',
  cancel: '取消',
} as const

const PRIORITY_RANK: Record<PriorityCode, number> = {
  P1: 1,
  P2: 2,
  P3: 3,
  P4: 4,
}

const route = useRoute()
const bannerStore = useErrorBannerStore()
const metadataStore = useMetadataStore()
const ticketsStore = useTicketsStore()
const authStore = useAuthStore()
const allowsTicketAction = useTicketActions(authStore)

const queue = ref<FaultTicketOut[]>([])
const loadingQueue = ref(false)
const queueStale = ref(false)
const selectedTicketId = ref<number | null>(null)
const selectedDetail = ref<FaultTicketDetailOut | null>(null)
const loadingDetail = ref(false)
const detailLoadFailed = ref(false)
let selectionGeneration = 0
let candidateRequest = 0

const candidatesOpen = ref(false)
const candidatesData = ref<DispatchCandidatesResponseOut | null>(null)
const loadingCandidates = ref(false)
const selectedTechAccountId = ref<number | undefined>(undefined)
const dispatchRemark = ref('')
const reassignReason = ref('')
const reassignEscalate = ref(false)
watch(selectedTicketId, () => {
  selectionGeneration++
  candidateRequest++
  loadingCandidates.value = false
}, { flush: 'sync' })

const slaScanning = ref(false)
const lastSlaScan = ref<SlaScanResponseOut | null>(null)

const filters = ref<{
  region_id: number | undefined
  priority: PriorityCode | undefined
  status: TicketStatus | undefined
  is_sla_overdue: boolean
  keyword: string
}>({
  region_id: undefined,
  priority: undefined,
  status: undefined,
  is_sla_overdue: false,
  keyword: '',
})

const selectedTicket = computed<FaultTicketOut | null>(() => {
  if (selectedDetail.value && selectedDetail.value.id === selectedTicketId.value) {
    return selectedDetail.value
  }
  return queue.value.find((t) => t.id === selectedTicketId.value) ?? queue.value[0] ?? null
})

const isReassignMode = computed(() => selectedDetail.value?.status === 'DISPATCHED')

const recoveryTicketIds = computed(() => [...new Set([
  ...Object.keys(ticketsStore.recoverableOperations),
  ...Object.keys(ticketsStore.operationNotices),
])].map(Number))

function canStartDispatch(now?: number): boolean {
  const detail = selectedDetail.value
  if (!detail || detail.id !== selectedTicketId.value || queueStale.value || loadingDetail.value || detailLoadFailed.value) return false
  if (
    ticketsStore.operationStorageError ||
    ticketsStore.ticketIntents[detail.id] ||
    ticketsStore.recoverableOperations[detail.id] ||
    ticketsStore.checkingOperationIds.includes(detail.id) ||
    ticketsStore.staleTicketIds.includes(detail.id) ||
    ticketsStore.writingTicketIds.includes(detail.id)
  ) return false
  return allowsTicketAction(isReassignMode.value ? 'reassign' : 'dispatch', detail, now)
}
const canOpenDispatch = computed(() => canStartDispatch())

const selectedRegionDisplay = computed(() => {
  const t = selectedTicket.value
  if (!t) return '—'
  if (t.region_name) return `${t.region_name} (#${t.region_id})`
  const matched = metadataStore.regions.find((r) => r.id === t.region_id)
  return matched ? `${matched.name} (#${matched.id})` : `区域 #${t.region_id}`
})

const selectedEligibleCandidate = computed<DispatchCandidateItem | null>(
  () => candidatesData.value?.candidates.find((c) => c.account_id === selectedTechAccountId.value) ?? null,
)

const canDispatch = computed(() => {
  if (loadingCandidates.value) return false
  if (!selectedTicket.value || !canOpenDispatch.value || !selectedEligibleCandidate.value) return false
  if (isReassignMode.value && reassignReason.value.trim().length === 0) return false
  return true
})

function sortQueue(items: FaultTicketOut[]): FaultTicketOut[] {
  return [...items].sort((a, b) => {
    const tierDiff = (STATUS_TIER[a.status] ?? 9) - (STATUS_TIER[b.status] ?? 9)
    if (tierDiff !== 0) return tierDiff
    const pa = a.priority ? PRIORITY_RANK[a.priority] : 9
    const pb = b.priority ? PRIORITY_RANK[b.priority] : 9
    if (pa !== pb) return pa - pb
    const da = a.repair_deadline_at ? new Date(a.repair_deadline_at).getTime() : Number.MAX_SAFE_INTEGER
    const db = b.repair_deadline_at ? new Date(b.repair_deadline_at).getTime() : Number.MAX_SAFE_INTEGER
    if (da !== db) return da - db
    return b.id - a.id
  })
}

let selectedDetailRequest = 0
async function loadSelectedDetail(ticketId: number): Promise<void> {
  const request = ++selectedDetailRequest
  selectedDetail.value = null
  detailLoadFailed.value = false
  loadingDetail.value = true
  try {
    const result = await ticketsStore.fetchDetail(ticketId)
    if (request === selectedDetailRequest && selectedTicketId.value === ticketId) selectedDetail.value = result
  } catch {
    if (request === selectedDetailRequest && selectedTicketId.value === ticketId) detailLoadFailed.value = true
  } finally {
    if (request === selectedDetailRequest) loadingDetail.value = false
  }
}

let queueRequest = 0
let activeQueueRequest = 0
watch(() => authStore.sessionGeneration, () => {
  queueRequest++
  selectedDetailRequest++
  candidateRequest++
  loadingCandidates.value = false
  activeQueueRequest = 0
  loadingQueue.value = false
  loadingDetail.value = false
  queue.value = []
  queueStale.value = false
  selectedTicketId.value = null
  selectedDetail.value = null
  detailLoadFailed.value = false
  candidatesData.value = null
  candidatesOpen.value = false
}, { flush: 'sync' })
watch(() => ticketsStore.writeRevision, () => {
  queueRequest++
  queueStale.value = true
  activeQueueRequest = 0
  loadingQueue.value = false
}, { flush: 'sync' })
async function loadQueue(): Promise<void> {
  const request = ++queueRequest
  activeQueueRequest = request
  loadingQueue.value = true
  queueStale.value = true
  try {
    const status = filters.value.status
    const commonParams = {
      region_id: filters.value.region_id,
      priority: filters.value.priority,
      is_sla_overdue: filters.value.is_sla_overdue ? true : undefined,
      keyword: filters.value.keyword.trim() || undefined,
    }

    const fetchPage = async (status: TicketStatus, page: number, pageSize: number) => {
      const { data } = await apiClient.get<PaginatedResponse<FaultTicketOut>>('/tickets', {
        params: { ...commonParams, status, page, page_size: pageSize },
        metaFlags: { skipGlobalErrorBanner: true },
      })
      return data
    }
    let items: FaultTicketOut[] = []
    if (status) {
      const fetched = await fetchAllPages((page, pageSize) =>
        fetchPage(status, page, pageSize),
      )
      items = fetched.filter((t) => QUEUE_STATUSES.includes(t.status))
    } else {
      const responses = await Promise.all(
        QUEUE_STATUSES.map((st) =>
          fetchAllPages((page, pageSize) =>
            fetchPage(st, page, pageSize),
          ),
        ),
      )
      const dedup = new Map<number, FaultTicketOut>()
      for (const fetched of responses) {
        for (const item of fetched) {
          dedup.set(item.id, item)
        }
      }
      items = Array.from(dedup.values())
    }

    if (request !== queueRequest) return
    queue.value = sortQueue(items)
    queueStale.value = false

    const queryTicketId = Number(route.query.ticketId)
    if (selectedTicketId.value === null && Number.isFinite(queryTicketId)) {
      const target = queue.value.find((t) => t.id === queryTicketId)
      if (target) selectedTicketId.value = target.id
    }
    if (queue.value.length > 0 && !queue.value.some((t) => t.id === selectedTicketId.value)) {
      selectedTicketId.value = queue.value[0].id
      candidatesOpen.value = false
      candidatesData.value = null
      selectedTechAccountId.value = undefined
    }
    if (queue.value.length === 0) {
      selectedTicketId.value = null
      selectedDetail.value = null
      detailLoadFailed.value = false
      candidatesOpen.value = false
      candidatesData.value = null
      selectedTechAccountId.value = undefined
    } else if (selectedTicketId.value !== null) {
      await loadSelectedDetail(selectedTicketId.value)
    }
  } catch (err: unknown) {
    if (request === queueRequest && isApiError(err) && err.httpStatus !== 401) bannerStore.showFromApiError(err)
  } finally {
    if (request === activeQueueRequest) {
      activeQueueRequest = 0
      loadingQueue.value = false
    }
  }
}

async function openCandidateDrawer(): Promise<void> {
  if (!selectedTicket.value || !canStartDispatch(Date.now())) return
  const token = authStore.sessionGeneration
  const ticketId = selectedTicket.value.id
  const selection = selectionGeneration
  const request = ++candidateRequest
  const isCurrent = () => request === candidateRequest && selection === selectionGeneration && token === authStore.sessionGeneration && selectedTicketId.value === ticketId
  loadingCandidates.value = true
  candidatesOpen.value = true
  candidatesData.value = null
  selectedTechAccountId.value = undefined
  try {
    const res = await getDispatchCandidatesApi(ticketId, true)
    if (!isCurrent()) return
    candidatesData.value = res
    if (res.candidates.length > 0) {
      selectedTechAccountId.value = res.candidates[0].account_id
    }
  } catch (err: unknown) {
    if (isCurrent() && isApiError(err) && err.httpStatus !== 401) bannerStore.showFromApiError(err)
  } finally {
    if (isCurrent()) loadingCandidates.value = false
  }
}

async function handleSelectTicket(ticket: FaultTicketOut): Promise<void> {
  selectedTicketId.value = ticket.id
  candidatesOpen.value = false
  candidatesData.value = null
  selectedTechAccountId.value = undefined
  dispatchRemark.value = ''
  reassignReason.value = ''
  reassignEscalate.value = false
  await loadSelectedDetail(ticket.id)
}

async function handleConfirmDispatch(): Promise<void> {
  if (!selectedTicket.value || !selectedEligibleCandidate.value || !canStartDispatch(Date.now())) return
  const ticket = selectedTicket.value
  const token = authStore.sessionGeneration
  const selection = selectionGeneration
  const reassignMode = isReassignMode.value
  const tech = selectedEligibleCandidate.value
  const summary = [
    `工单号：${ticket.ticket_no}`,
    `维修员：${tech.full_name} (${tech.username})`,
    `所属区域：${selectedRegionDisplay.value}`,
    `维修截止时间：${formatRepairDeadline(ticket.repair_deadline_at, ticket.status)}`,
    reassignMode ? `改派原因：${reassignReason.value.trim()}` : '',
  ]
    .filter(Boolean)
    .join('\n')

  const confirmed = await confirmAction({ title: reassignMode ? '确认改派工单' : '确认派工', content: summary, okText: '确认', cancelText: '取消' })
  if (!confirmed) return

  if (token !== authStore.sessionGeneration || selection !== selectionGeneration || selectedTicketId.value !== ticket.id || reassignMode !== isReassignMode.value || !canDispatch.value || !canStartDispatch(Date.now())) return
  try {
    if (reassignMode) {
      await ticketsStore.reassign(ticket.id, {
        technician_account_id: tech.account_id,
        scope_authorization_id: tech.scope_authorization_id,
        reason: reassignReason.value.trim(),
        escalate: reassignEscalate.value,
      })
    } else {
      await ticketsStore.dispatch(ticket.id, {
        technician_account_id: tech.account_id,
        scope_authorization_id: tech.scope_authorization_id,
        dispatch_mode: candidatesData.value?.candidates[0]?.account_id === tech.account_id ? 'AUTO_RECOMMENDED' : 'MANUAL',
        remark: dispatchRemark.value.trim() || null,
      })
    }
    if (token !== authStore.sessionGeneration) return
    Message.success(`${ticket.ticket_no} ${reassignMode ? '改派成功' : '派工成功'}`)
    if (selection !== selectionGeneration || selectedTicketId.value !== ticket.id) return
    queueStale.value = true
    selectedDetail.value = null
    reassignReason.value = ''
    reassignEscalate.value = false
    dispatchRemark.value = ''
    candidatesOpen.value = false
    candidatesData.value = null
    selectedTechAccountId.value = undefined
    await loadQueue()
  } catch (err: unknown) {
    if (token !== authStore.sessionGeneration) return
    if (hasFencedReceipt(ticket.id, err)) {
      await refreshRecoveredTicket(ticket.id)
      return
    }
    if (selection !== selectionGeneration || selectedTicketId.value !== ticket.id) return
    if (isApiError(err)) {
      bannerStore.showFromApiError(err)
      if (err.error.code === 'DISPATCH_TECHNICIAN_NOT_ELIGIBLE') {
        await openCandidateDrawer()
      }
    } else {
      Message.error('派工操作未完成，请查看未决操作提示。')
    }
  }
}

function hasFencedReceipt(ticketId: number, error: unknown): boolean {
  if (!isApiError(error) || !error.standardResponse || error.httpStatus !== 409) return false
  const receipt = ticketsStore.operationNotices[ticketId]
  return (error.error.code === 'OPERATION_FENCED' && receipt === 'FENCED_RESULT_UNKNOWN') ||
    (error.error.code === 'OPERATION_OLD_EPOCH' && receipt === 'OLD_EPOCH_RESULT_UNKNOWN')
}

async function refreshRecoveredTicket(ticketId: number): Promise<void> {
  queueStale.value = true
  if (selectedTicketId.value === ticketId) {
    candidateRequest++
    loadingCandidates.value = false
    candidatesOpen.value = false
    candidatesData.value = null
    selectedTechAccountId.value = undefined
    dispatchRemark.value = ''
    reassignReason.value = ''
    reassignEscalate.value = false
  }
  await loadQueue()
}

async function retryTicketIntent(ticketId: number): Promise<void> {
  const intent = ticketsStore.ticketIntents[ticketId]
  if (!intent || intent.phase !== 'unknown' || ticketsStore.operationStorageError || ticketsStore.checkingOperationIds.includes(ticketId)) return
  const token = authStore.sessionGeneration
  try {
    await ticketsStore.retryTicketIntent(ticketId)
    if (token !== authStore.sessionGeneration) return
    Message.success(`工单 #${ticketId} 的${INTENT_LABELS[intent.kind]}已确认`)
    await refreshRecoveredTicket(ticketId)
  } catch (err: unknown) {
    if (token !== authStore.sessionGeneration) return
    if (hasFencedReceipt(ticketId, err)) await refreshRecoveredTicket(ticketId)
    else if (isApiError(err)) bannerStore.showFromApiError(err)
    else Message.error('重试未完成，请查看未决操作提示。')
  }
}

async function handleSlaScan(): Promise<void> {
  if (ticketsStore.operationStorageError) return
  slaScanning.value = true
  try {
    const res = await triggerSlaScanApi()
    lastSlaScan.value = res
    Message.success(
      `SLA 扫描完成：标记超时 ${res.marked_overdue}，超时改派 ${res.timeout_reassigned}，通知 ${res.notifications_created}`,
    )
    await loadQueue()
  } catch {
    // 全局错误横幅已处理
  } finally {
    slaScanning.value = false
  }
}

function resetFilters(): void {
  filters.value = {
    region_id: undefined,
    priority: undefined,
    status: undefined,
    is_sla_overdue: false,
    keyword: '',
  }
  void loadQueue()
}

onMounted(async () => {
  bannerStore.clear()
  try {
    await Promise.all([metadataStore.loadRegions(), loadQueue()])
  } catch {
    // 全局错误横幅已处理
  }
})
</script>

<template>
  <div class="dispatch-page">
    <a-alert v-if="ticketsStore.operationStorageError" type="error" :closable="false" show-icon>
      无法读取或保存本页的操作恢复记录，已暂停工单写入。请检查浏览器的会话存储设置。
    </a-alert>
    <TicketOperationRecovery
      v-for="ticketId in recoveryTicketIds"
      :key="ticketId"
      :ticket-id="ticketId"
      @resolved="refreshRecoveredTicket"
    />
    <a-alert v-for="intent in Object.values(ticketsStore.ticketIntents)" :key="intent.ticketId" type="warning" :closable="false" show-icon>
      工单 #{{ intent.ticketId }} 的{{ INTENT_LABELS[intent.kind] }}{{ intent.phase === 'inFlight' ? '正在提交，跨页面操作已暂停。' : '结果未知，跨页面操作已暂停。' }}
      <a-button
        v-if="intent.phase === 'unknown'"
        :disabled="ticketsStore.operationStorageError || ticketsStore.checkingOperationIds.includes(intent.ticketId)"
        @click="retryTicketIntent(intent.ticketId)"
      >
        使用原请求重试
      </a-button>
    </a-alert>
    <a-alert v-if="queueStale || (selectedTicket && ticketsStore.staleTicketIds.includes(selectedTicket.id))" type="warning" :closable="false" show-icon>
      列表或工单详情需要刷新。请重新加载后再操作。
      <a-button @click="loadQueue">重新加载</a-button>
    </a-alert>
    <a-alert v-if="detailLoadFailed" type="warning" :closable="false" show-icon>
      工单详情加载失败，已暂停派工和改派。请重新加载后再操作。
      <a-button @click="loadQueue">重新加载</a-button>
    </a-alert>
    <div class="tomori-page-header">
      <div>
        <h2 class="tomori-page-title">区域派单调度台</h2>
        <div class="page-sub">
          筛选并选择工单，核对区域和截止时间后，选择有授权的维修人员。
        </div>
      </div>
      <a-button
        status="warning"
        data-testid="sla-scan-trigger-btn"
        :disabled="slaScanning || ticketsStore.operationStorageError"
        @click="handleSlaScan"
      >
        {{ slaScanning ? '扫描中...' : '手动触发 SLA 扫描（演示/运维用）' }}
      </a-button>
    </div>

    <a-alert
      v-if="lastSlaScan"
      type="info"
      closable
      show-icon
      style="margin-bottom: 12px"
      :title="`SLA 扫描结果：标记超时 ${lastSlaScan.marked_overdue} 条，超时回收 ${lastSlaScan.timeout_reassigned} 条，通知创建 ${lastSlaScan.notifications_created} 条`"
      @close="lastSlaScan = null"
    />

    <div class="dispatch-steps" aria-label="派工步骤"><span><b>01</b> 筛选队列</span><span><b>02</b> 选择工单</span><span><b>03</b> 核对并派工</span></div>
    <a-row :gutter="16">
      <!-- Left: Filters -->
      <a-col :xs="24" :lg="5" style="margin-bottom: 16px">
        <a-card>
          <div class="panel-heading"><div><h2>队列筛选</h2><p>缩小需要处理的工单范围</p></div><span>01</span></div>
          <div style="display: flex; flex-direction: column; gap: 10px">
            <label><div class="field-label">区域</div><a-select :model-value="filters.region_id" allow-clear placeholder="全部授权区域" @change="(value) => { filters.region_id = typeof value === 'number' ? value : undefined }"><a-option v-for="r in metadataStore.regions" :key="r.id" :value="r.id">{{ r.name }}</a-option></a-select></label>
            <label><div class="field-label">优先级</div><a-select :model-value="filters.priority" allow-clear placeholder="全部优先级" @change="(value) => { filters.priority = value ? value as PriorityCode : undefined }"><a-option v-for="p in PRIORITY_META" :key="p.code" :value="p.code">{{ p.code }} {{ p.label }}</a-option></a-select></label>
            <label><div class="field-label">调度状态</div><a-select :model-value="filters.status" allow-clear placeholder="全部调度态" @change="(value) => { filters.status = value ? value as TicketStatus : undefined }"><a-option v-for="st in QUEUE_STATUSES" :key="st" :value="st">{{ TICKET_STATUS_META[st].label }} ({{ st }})</a-option></a-select></label>
            <label><div class="field-label">关键词</div><a-input v-model="filters.keyword" placeholder="工单号 / 标题 / 点位" @press-enter="loadQueue" /></label>
            <a-checkbox v-model="filters.is_sla_overdue">仅看 SLA 已超时</a-checkbox>
            <div style="display: flex; gap: 8px">
              <a-button
                
                type="primary"
                style="flex: 1"
                :disabled="loadingQueue"
                @click="loadQueue"
              >
                刷新队列
              </a-button>
              <a-button style="flex: 1" @click="resetFilters">重置</a-button>
            </div>
          </div>
        </a-card>
      </a-col>

      <!-- Middle: Queue -->
      <a-col :xs="24" :lg="12" style="margin-bottom: 16px">
        <a-card>
          <div class="panel-heading"><div><h2>工单队列（{{ queue.length }}）</h2><p>待派工 / 返修待派工置顶</p></div><span>02</span></div>
          <div v-if="loadingQueue" class="hint-text">加载中...</div>
          <div v-else-if="queue.length === 0" class="hint-text">暂无匹配工单</div>
          <div v-else class="queue-list">
            <div
              v-for="t in queue"
              :key="t.id"
              :data-testid="`dispatch-queue-row-${t.ticket_no}`"
              class="queue-row"
              role="button"
              tabindex="0"
              :aria-pressed="selectedTicket?.id === t.id"
              :class="{ 'is-selected': selectedTicket?.id === t.id, 'is-overdue': t.is_sla_overdue }"
              @click="handleSelectTicket(t)"
              @keydown.enter.prevent="handleSelectTicket(t)"
              @keydown.space.prevent="handleSelectTicket(t)"
            >
              <div style="display: flex; justify-content: space-between; gap: 8px; align-items: center; flex-wrap: wrap">
                <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                  <strong>{{ t.ticket_no }}</strong>
                  <PriorityTag :priority="t.priority" />
                  <a-tag v-if="t.status === 'REWORK_PENDING_DISPATCH' || t.rework_count > 0" color="red" size="small">返修 (第 {{ Math.max(t.rework_count, 1) }} 轮)</a-tag>
                  <a-tag v-if="t.is_sla_overdue" color="red" size="small">超时</a-tag>
                </div>
                <StatusTag :status="t.status" />
              </div>
              <div class="queue-sub">
                <span>{{ FAULT_TYPE_LABELS[t.fault_type] }} · {{ t.title }}</span>
                <span>维修截止：{{ formatRepairDeadline(t.repair_deadline_at, t.status) }}</span>
              </div>
            </div>
          </div>
        </a-card>
      </a-col>

      <!-- Right: Detail & Regional Dispatch -->
      <a-col :xs="24" :lg="7" style="margin-bottom: 16px">
        <a-card v-if="selectedTicket">
          <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 10px">
            <div><div class="panel-eyebrow">03 · 核对并派工</div><h2 class="selected-heading">{{ selectedTicket.ticket_no }}</h2></div>
            <router-link :to="`/tickets/${selectedTicket.id}`" class="quick-link">工单详情</router-link>
          </div>

          <div style="display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px">
            <a-tag data-testid="dispatch-region-badge" color="gray" size="small">区域：{{ selectedRegionDisplay }}</a-tag>
            <PriorityTag :priority="selectedTicket.priority" />
            <StatusTag :status="selectedTicket.status" />
            <a-tag v-if="selectedTicket.is_sla_overdue" data-testid="workorder-sla-overdue-badge" :data-overdue-stage="selectedTicket.overdue_stage || 'REPAIR'" color="red" size="small">
              SLA 超时 ({{ selectedTicket.overdue_stage || 'REPAIR' }}) {{ formatOverdueDuration(selectedTicket.overdue_stage === 'RESPONSE' ? selectedTicket.response_deadline_at : selectedTicket.repair_deadline_at) }}
            </a-tag>
          </div>

          <div class="sla-meta-box">
            <div>故障点位：{{ selectedTicket.point_code || `#${selectedTicket.lighting_point_id}` }} {{ selectedTicket.point_name || '' }}</div>
            <div>响应截止：{{ formatResponseDeadline(selectedTicket.response_deadline_at) }}</div>
            <div>维修截止：{{ formatRepairDeadline(selectedTicket.repair_deadline_at, selectedTicket.status) }}</div>
            <div>确认时间：{{ formatDateTime(selectedTicket.confirmed_at) }}</div>
            <div v-if="loadingDetail" class="hint-text">正在刷新工单详情...</div>
          </div>

          <a-alert
            v-if="selectedTicket.status === 'MANUAL_REVIEW'"
            type="error"
            :closable="false"
            show-icon
            style="margin-top: 10px"
            title="当前工单处于人工复核中（MANUAL_REVIEW），需先到工单详情页执行复核裁决。"
          />

          <a-button
            
            type="primary"
            style="width: 100%; margin: 12px 0"
            data-testid="dispatch-open-btn"
            :disabled="!canOpenDispatch || loadingCandidates"
            @click="openCandidateDrawer"
          >
            {{ loadingCandidates ? '查询区域候选人中...' : isReassignMode ? '加载改派候选维修员' : '加载区域授权维修员推荐列表' }}
          </a-button>

          <div v-if="candidatesOpen && candidatesData">
            <div
              v-if="candidatesData.candidates.length === 0"
              data-testid="dispatch-candidate-empty"
              class="empty-notice"
            >
              本区域当前没有可用维修员
            </div>

            <label style="display: block; margin-bottom: 10px">
              <div class="field-label">选择维修人员（含不合格项 reason 展示）</div>
              <a-select v-model="selectedTechAccountId" placeholder="选择区域维修人员" data-testid="dispatch-assignee-select">
                <a-option
                  v-for="(item, idx) in candidatesData.candidates"
                  :key="`cand-${item.account_id}`"
                  :value="item.account_id"
                  :label="`${item.full_name} (${item.username})`"
                  :data-testid="`dispatch-assignee-option-${item.username}`"
                  data-eligible="true"
                >
                  <div class="dispatch-option-row">
                    <span>
                      {{ item.full_name }} ({{ item.username }})
                      <small style="color: var(--tomori-text-muted)">
                        {{ item.active_dispatch_count }}/{{ item.max_active_dispatch }}
                      </small>
                    </span>
                    <span>
                      <a-tag v-if="idx === 0" :data-testid="`dispatch-recommended-tag-${item.username}`" color="green" size="small" style="margin-right: 4px">推荐</a-tag>
                      <small>{{ formatConfidence(item.recommend_score) }}</small>
                    </span>
                  </div>
                </a-option>

                <a-option
                  v-for="ex in candidatesData.excluded"
                  :key="`excl-${ex.account_id}`"
                  :value="ex.account_id"
                  :label="`${ex.full_name} (${ex.username}) - ${getNotEligibleReasonText(ex.reason)}`"
                  :disabled="true"
                  :data-testid="`dispatch-assignee-option-${ex.username}`"
                  data-eligible="false"
                  :data-reason="ex.reason"
                >
                  <div class="dispatch-option-row">
                    <span>
                      {{ ex.full_name }} ({{ ex.username }})
                      <small style="color: var(--tomori-text-muted)">
                        {{ ex.active_dispatch_count }}/{{ ex.max_active_dispatch }}
                      </small>
                    </span>
                    <span style="color: var(--tomori-danger); font-size: 12px">
                      {{ getNotEligibleReasonText(ex.reason) }}
                    </span>
                  </div>
                </a-option>
              </a-select>
            </label>

            <div v-if="candidatesData.excluded.length > 0" class="excluded-box">
              <div style="font-weight: 600; margin-bottom: 4px">已排除人员及原因：</div>
              <div v-for="ex in candidatesData.excluded" :key="`excl-txt-${ex.account_id}`">
                • {{ ex.full_name }} ({{ ex.username }})：{{ getNotEligibleReasonText(ex.reason) }}
                [{{ ex.active_dispatch_count }}/{{ ex.max_active_dispatch }}]
              </div>
            </div>

            <div v-if="isReassignMode" style="margin-top: 10px">
              <label style="display: block">
                <div class="field-label">改派理由（必填）</div>
                <a-textarea v-model="reassignReason" placeholder="请输入改派原因" />
              </label>
              <a-checkbox v-model="reassignEscalate" style="margin-top: 8px">将原派工标记为已升级 (ESCALATED)</a-checkbox>
            </div>
            <label v-else style="display: block; margin-top: 10px">
              <div class="field-label">派工备注（可选）</div>
              <a-input v-model="dispatchRemark" placeholder="派工要求或现场提示" />
            </label>

            <a-button
              
              type="primary" status="success"
              style="width: 100%; margin-top: 12px"
              data-testid="dispatch-confirm-btn"
              :disabled="!canDispatch"
              @click="handleConfirmDispatch"
            >
              {{ selectedTicket && ticketsStore.ticketIntents[selectedTicket.id]?.phase === 'inFlight' ? '提交中...' : isReassignMode ? '确认改派' : '确认派工' }}
            </a-button>
          </div>

          <div class="quick-links">
            <router-link :to="`/tickets/${selectedTicket.id}`" class="quick-link">完整工单详情</router-link>
            <router-link :to="`/tickets/${selectedTicket.id}`" class="quick-link">手工调级 (Regrade)</router-link>
            <router-link :to="`/tickets/${selectedTicket.id}`" class="quick-link">人工复核裁决</router-link>
          </div>
        </a-card>
        <a-card v-else class="dispatch-empty"><span class="panel-eyebrow">03 · 核对并派工</span><h2>选择一张工单</h2><p>从队列中选择工单后，可查看点位、时限与区域授权维修人员。</p></a-card>
      </a-col>
    </a-row>
  </div>
</template>

<style scoped>
.dispatch-page { min-width: 0; }
.page-sub { color: var(--tomori-text-secondary); font-size: 13px; margin-top: 4px; }
.dispatch-steps { display: flex; flex-wrap: wrap; gap: 12px 28px; margin: 0 0 16px; padding: 14px 20px; border: 1px solid var(--tomori-border); border-radius: 6px; background: var(--tomori-surface); font-size: 13px; color: var(--tomori-text-secondary); }
.dispatch-steps b { display: inline-block; color: #0e42d2; background: #e8f3ff; font-weight: 500; padding: 3px 6px; border-radius: 4px; margin-right: 6px; font-variant-numeric: tabular-nums; }
.panel-heading { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; padding-bottom: 14px; margin-bottom: 16px; border-bottom: 1px solid var(--tomori-border); }
.panel-heading h2, .dispatch-empty h2 { margin: 0; font-size: 16px; font-weight: 600; }
.panel-heading p, .dispatch-empty p { margin: 4px 0 0; color: var(--tomori-text-secondary); font-size: 12px; line-height: 1.6; }
.panel-heading > span, .panel-eyebrow { color: #0e42d2; font-size: 12px; font-weight: 500; font-variant-numeric: tabular-nums; }
.selected-heading { margin: 4px 0 0; font-size: 16px; font-weight: 600; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
.hint-text { font-size: 13px; color: var(--tomori-text-muted); }
.queue-list { display: flex; flex-direction: column; gap: 8px; }
.queue-row { border: 1px solid var(--tomori-border); border-radius: 4px; padding: 14px; cursor: pointer; transition: border-color 0.2s, background-color 0.2s; font-variant-numeric: tabular-nums; }
.queue-row:hover { border-color: #94bfff; }
.queue-row.is-selected { border-color: #165dff; background: #e8f3ff; }
.queue-row.is-overdue { border-left: 4px solid var(--tomori-danger); }
.queue-sub { display: flex; flex-direction: column; gap: 4px; margin-top: 10px; font-size: 13px; color: var(--tomori-text-secondary); overflow-wrap: anywhere; }
.sla-meta-box { background: var(--tomori-surface-muted); border-radius: 4px; padding: 12px; display: flex; flex-direction: column; gap: 4px; font-size: 13px; line-height: 1.7; color: var(--tomori-text-secondary); font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.empty-notice { background: #ffece8; border: 1px solid #fdcdc5; color: var(--tomori-danger); border-radius: 4px; padding: 10px 12px; font-size: 13px; font-weight: 500; margin-bottom: 10px; }
.excluded-box { background: #fff7f5; border: 1px solid #fdcdc5; border-radius: 4px; padding: 10px 12px; font-size: 12px; color: var(--tomori-danger); line-height: 1.7; overflow-wrap: anywhere; }
.field-label { font-size: 13px; font-weight: 500; margin-bottom: 6px; color: var(--tomori-text-secondary); }
.panel-heading + div > .field-label { margin: 4px 0 -6px; }
.quick-links { margin-top: 16px; padding-top: 14px; border-top: 1px solid var(--tomori-border); display: flex; flex-wrap: wrap; gap: 10px; }
.quick-link { font-size: 13px; color: #0e42d2; text-decoration: none; }
.quick-link:hover { text-decoration: underline; }
.dispatch-option-row { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.dispatch-empty { min-height: 150px; }
.dispatch-empty h2 { margin-top: 12px; }
@media (max-width: 767px) { .dispatch-option-row { flex-wrap: wrap; gap: 4px 8px; } .queue-row { padding: 16px; } .dispatch-page :deep(.arco-select-view), .dispatch-page :deep(.arco-btn) { min-height: 44px; } }
</style>
