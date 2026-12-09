<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import AccessibleModal from '@/components/AccessibleModal.vue'
import PriorityTag from '@/components/PriorityTag.vue'
import StatusTag from '@/components/StatusTag.vue'
import TicketOperationRecovery from '@/components/TicketOperationRecovery.vue'
import { getDispatchCandidatesApi } from '@/api/dispatches'
import { useTicketActions, type TicketAction } from '@/features/tickets/actions'
import {
  FAULT_TYPE_LABELS,
  OVERDUE_STAGE_LABELS,
  REPORT_SOURCE_LABELS,
} from '@/shared/enums'
import { isApiError } from '@/shared/api'
import {
  formatDateTime,
  formatOverdueDuration,
  formatRepairDeadline,
  formatResponseDeadline,
  getPassedSlaDeadlineStage,
} from '@/shared/format'
import type {
  DispatchCandidateItem,
  DispatchExcludedItem,
  FaultTicketDetailOut,
} from '@/shared/types'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useTicketsStore } from '@/stores/tickets'
import { useUploadLimitsStore } from '@/shared/uploadLimits'
import { pinia } from '@/stores/pinia'
import TicketActionModals from './components/TicketActionModals.vue'
import TicketEvidenceAcceptanceCard from './components/TicketEvidenceAcceptanceCard.vue'
import TicketHistorySection from './components/TicketHistorySection.vue'
import TicketManagementSidebar from './components/TicketManagementSidebar.vue'
import {
  formatIntentSummary,
  handleModalError,
  INTENT_LABELS,
  isTicketWriteBlocked,
  type RetriedIntentSignal,
} from './ticketDetailHelpers'

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()
const ticketsStore = useTicketsStore()
const bannerStore = useErrorBannerStore()
const uploadLimits = useUploadLimitsStore(pinia)

function loadUploadLimits(): void { void uploadLimits.load().catch(() => {}) }
onMounted(loadUploadLimits)
watch(() => authStore.token, (token) => { if (token) loadUploadLimits() })

const ticketId = computed<number>(() => Number(route.params.ticketId))
const viewGeneration = ref(0)
onBeforeUnmount(() => {
  viewGeneration.value++
})

function isSameContext(generation: number, expectedTicketId: number): boolean {
  return generation === viewGeneration.value && ticketId.value === expectedTicketId
}

const ticket = computed<FaultTicketDetailOut | null>(() => {
  if (!ticketsStore.detail) return null
  return ticketsStore.detail.id === ticketId.value ? ticketsStore.detail : null
})

const allowsTicketAction = useTicketActions(authStore)

const loadError = ref<string | null>(null)
const actionSuccessMessage = ref<string | null>(null)
const draftUnavailableVisible = ref(false)
const writeDialogOpen = ref(false)
const detailLoadedSeq = ref(0)
let retriedSeq = 0
const lastRetriedIntent = ref<RetriedIntentSignal | null>(null)
const evidenceAcceptanceRef = ref<InstanceType<typeof TicketEvidenceAcceptanceCard> | null>(null)
const modalsRef = ref<InstanceType<typeof TicketActionModals> | null>(null)

const loadingCandidates = ref(false)
const candidateList = ref<DispatchCandidateItem[]>([])
const excludedList = ref<DispatchExcludedItem[]>([])

let candidateRequest = 0
async function loadDispatchCandidates(id: number): Promise<void> {
  const generation = viewGeneration.value
  const request = ++candidateRequest
  const isCurrent = () => request === candidateRequest && isSameContext(generation, id)
  loadingCandidates.value = true
  candidateList.value = []
  excludedList.value = []
  try {
    const res = await getDispatchCandidatesApi(id, true)
    if (!isCurrent()) return
    candidateList.value = res.candidates
    excludedList.value = res.excluded
  } catch (err: unknown) {
    if (isCurrent() && isApiError(err) && err.httpStatus !== 401) bannerStore.showFromApiError(err)
  } finally {
    if (isCurrent()) loadingCandidates.value = false
  }
}

async function handleSaveDraft(): Promise<void> {
  await evidenceAcceptanceRef.value?.handleSaveDraft()
}

defineExpose({
  handleSaveDraft,
})

// 权限裁决统一走 actions.ts can()
const detailStale = computed(() => ticketsStore.staleTicketIds.includes(ticketId.value))
const ticketIntent = computed(() => ticketsStore.ticketIntents[ticketId.value])
const recoverableOperation = computed(() => ticketsStore.recoverableOperations[ticketId.value])
const recoveryChecking = computed(() => ticketsStore.checkingOperationIds.includes(ticketId.value))
const canRetryTicketIntent = computed(() => ticketIntent.value?.phase === 'unknown' &&
  Boolean(recoverableOperation.value) && !recoveryChecking.value && !ticketsStore.operationStorageError)
const intentSummary = computed<string[]>(() => formatIntentSummary(ticketIntent.value))

const ticketWriteBlocked = computed(() => isTicketWriteBlocked(ticketsStore, ticketId.value))
function canStartTicketAction(action: TicketAction, now?: number): boolean {
  return !ticketWriteBlocked.value && allowsTicketAction(action, ticket.value, now)
}
const canConfirmDraft = computed(() => canStartTicketAction('confirm'))
const canCancelTicket = computed(() => canStartTicketAction('cancel'))
const canRegradeTicket = computed(() => canStartTicketAction('regrade'))
const canDispatchTicket = computed(() => canStartTicketAction('dispatch'))
const canReassignTicket = computed(() => canStartTicketAction('reassign'))
const canAcceptTicket = computed(() => canStartTicketAction('acceptance'))
const canReviewResolve = computed(() => canStartTicketAction('review-resolve'))

const passedSlaDeadlineStage = computed(() => {
  const t = ticket.value
  return t && !t.is_sla_overdue ? getPassedSlaDeadlineStage(t) : null
})

const currentManualReviewReason = computed(() => {
  const t = ticket.value
  if (t?.status !== 'MANUAL_REVIEW') return null
  const reason = t.manual_review_reason
  if (!reason) return '未提供复核原因'

  // 维修员填写的文本也可能与系统原因代码相同。
  const reviewEntry = [...t.timeline].reverse().find(
    (entry) => entry.business_snapshot_json?.to_status === 'MANUAL_REVIEW',
  )
  if (reviewEntry?.action !== 'DISPATCH_ESCALATED') {
    if (reason === 'rework_threshold_exceeded') return '返修次数已超限'
    if (reason === 'dispatch_reject_threshold_exceeded') return '累计拒单次数已超限'
  }
  return `维修员异常升级：${reason}`
})

let loadDetailSeq = 0
async function loadDetail(): Promise<void> {
  if (!Number.isFinite(ticketId.value) || ticketId.value <= 0) {
    loadError.value = '无效的工单编号'
    return
  }
  const generation = viewGeneration.value
  const expectedTicketId = ticketId.value
  const session = authStore.sessionGeneration
  const request = ++loadDetailSeq
  const isCurrent = () => request === loadDetailSeq && session === authStore.sessionGeneration && isSameContext(generation, expectedTicketId)
  loadError.value = null
  try {
    await ticketsStore.fetchDetail(expectedTicketId)
    if (!isCurrent()) return
    detailLoadedSeq.value++
  } catch (err: unknown) {
    if (!isCurrent()) return
    if (isApiError(err)) {
      loadError.value = err.error.message || '加载工单详情失败'
    } else {
      loadError.value = '加载工单详情失败'
    }
  }
}

watch(() => authStore.sessionGeneration, () => {
  viewGeneration.value++
  loadDetailSeq++
  draftUnavailableVisible.value = false
  loadError.value = null
  actionSuccessMessage.value = null
  loadingCandidates.value = false
  candidateList.value = []
  excludedList.value = []
}, { flush: 'sync' })

watch(
  () => route.params.ticketId,
  () => {
    viewGeneration.value++
    loadDetailSeq++
    draftUnavailableVisible.value = false
    loadError.value = null
    actionSuccessMessage.value = null
    loadingCandidates.value = false
    candidateList.value = []
    excludedList.value = []
    void loadDetail()
  },
  { immediate: true },
)

async function retryTicketIntent(): Promise<void> {
  const intent = ticketIntent.value
  if (!intent || !canRetryTicketIntent.value) return
  const expectedTicketId = ticketId.value
  const generation = viewGeneration.value
  const kind = intent.kind
  bannerStore.clear()
  actionSuccessMessage.value = null
  try {
    const result = await ticketsStore.retryTicketIntent(expectedTicketId)
    if (!isSameContext(generation, expectedTicketId)) return
    lastRetriedIntent.value = { seq: ++retriedSeq, kind, result }
    actionSuccessMessage.value = '原操作已确认完成，请核对工单详情'
  } catch {
    // 保留共享意图，由原 payload 和 key 继续重试。
  }
}
</script>

<template>
  <div class="ticket-detail-page workflow-page">
    <a-alert v-if="uploadLimits.status === 'error'" type="warning" :closable="false" show-icon>
      无法获取图片上传限制，请重试后上传。
      <a-button @click="loadUploadLimits">重试</a-button>
    </a-alert>
    <a-alert v-if="ticketsStore.operationStorageError" type="warning" :closable="false" show-icon>
      无法访问或更新会话中的工单操作记录，工单写入已暂停。请检查浏览器的会话存储设置。
    </a-alert>
    <TicketOperationRecovery v-if="!writeDialogOpen && Number.isSafeInteger(ticketId) && ticketId > 0" :key="ticketId" :ticket-id="ticketId" />
    <a-alert v-if="detailStale && !ticketsStore.writingTicketIds.includes(ticketId)" type="warning" :closable="false" show-icon>
      工单详情需要刷新。请重新加载并核对最新状态后再操作。
      <a-button :disabled="ticketsStore.loadingDetail || recoveryChecking" @click="loadDetail">重新加载详情</a-button>
    </a-alert>
    <a-alert v-if="ticketIntent" type="warning" :closable="false" show-icon>
      <template v-if="ticketIntent.phase === 'inFlight'">
        此工单的「{{ INTENT_LABELS[ticketIntent.kind] }}」正在提交，暂不可执行其他写操作。离开页面后操作仍会继续，返回本工单可查看结果。
      </template>
      <template v-else>
        此工单的「{{ INTENT_LABELS[ticketIntent.kind] }}」结果未知。你可以查询结果或主动弃用，也可以核对下方原始内容后原样重试。
        <div data-testid="ticket-intent-summary">
          <div v-for="(line, index) in intentSummary" :key="index">{{ line }}</div>
        </div>
        <a-button :disabled="!canRetryTicketIntent" @click="retryTicketIntent">原样重试</a-button>
      </template>
    </a-alert>
    <div class="tomori-page-header">
      <div class="page-heading-group">
        <a-button @click="router.push('/tickets')">
          返回工单列表
        </a-button>
        <h1 class="tomori-page-title">工单详情</h1>
      </div>
      <a-button
        :disabled="ticketsStore.loadingDetail || recoveryChecking"
        @click="loadDetail"
      >
        刷新详情
      </a-button>
    </div>

    <a-alert
      v-if="actionSuccessMessage"
      type="success"
      :closable="false"
      show-icon
      style="margin-bottom: 16px"
    >
      {{ actionSuccessMessage }}
    </a-alert>

    <a-card v-if="ticketsStore.loadingDetail && !ticket" class="state-box">正在加载工单详情...</a-card>

    <a-card v-else-if="loadError && !ticket" class="state-box">
      <div style="margin-bottom: 12px">{{ loadError }}</div>
      <a-button :disabled="recoveryChecking" @click="loadDetail">重新加载</a-button>
    </a-card>

    <template v-else-if="ticket">
      <!-- 基本信息与 SLA 摘要 -->
      <a-card class="ticket-overview">
        <div class="detail-top-bar">
          <div class="detail-no-group">
            <strong data-testid="workorder-detail-no" class="detail-ticket-no">
              {{ ticket.ticket_no }}
            </strong>
            <PriorityTag :priority="ticket.priority" testid="workorder-detail-priority" />
            <StatusTag :status="ticket.status" testid="workorder-detail-status" />
            <a-tag v-if="ticket.confirmed_by_inspector" data-testid="workorder-detail-confirmed-badge" color="green" size="small">巡查员已确认</a-tag>
            <a-tag v-if="ticket.is_sla_overdue" data-testid="workorder-sla-overdue-badge" :data-overdue-stage="ticket.overdue_stage" color="red" size="small">
              SLA 已标记{{ ticket.overdue_stage ? OVERDUE_STAGE_LABELS[ticket.overdue_stage] ?? '超时' : '超时' }}
            </a-tag>
            <a-tag v-else-if="passedSlaDeadlineStage" data-testid="workorder-sla-deadline-passed" color="orange" size="small">
              {{ passedSlaDeadlineStage === 'RESPONSE' ? '响应' : '维修' }}截止时间已过
            </a-tag>
          </div>
          <div class="detail-actions-inline">
            <a-button
              v-if="canRegradeTicket"
              @click="modalsRef?.openRegradeDialog()"
            >
              手工调级
            </a-button>
            <a-button
              v-if="canDispatchTicket"
              type="primary"
              @click="modalsRef?.openDispatchDialog()"
            >
              立即派工
            </a-button>
          </div>
        </div>

        <h2 class="detail-title">{{ ticket.title }}</h2>
        <p v-if="ticket.description" class="detail-desc">{{ ticket.description }}</p>

        <div class="detail-summary-layout">
          <div class="detail-facts">
            <div class="detail-location-grid">
              <div class="meta-cell location-cell">
                <span class="meta-label">照明点位</span>
                <span class="meta-value">
                  {{ ticket.point_name || ticket.point_code || `点位 #${ticket.lighting_point_id}` }}
                  <span v-if="ticket.point_name && ticket.point_code" class="cell-sub"> · {{ ticket.point_code }}</span>
                </span>
              </div>
              <div class="meta-cell">
                <span class="meta-label">所属区域</span>
                <span class="meta-value">{{ ticket.region_name || `区域 #${ticket.region_id}` }}</span>
              </div>
            </div>
            <div class="detail-meta-grid">
              <div class="meta-cell">
                <span class="meta-label">故障类型</span>
                <span class="meta-value">{{ FAULT_TYPE_LABELS[ticket.fault_type] }}</span>
              </div>
              <div class="meta-cell">
                <span class="meta-label">报障来源</span>
                <span class="meta-value">{{ REPORT_SOURCE_LABELS[ticket.report_source] ?? ticket.report_source }}</span>
              </div>
              <div class="meta-cell">
                <span class="meta-label">返修次数</span>
                <span class="meta-value">
                  <span data-testid="workorder-detail-rework-count">{{ ticket.rework_count }}</span>
                </span>
              </div>
              <div class="meta-cell">
                <span class="meta-label">拒单累计 / 创建时间</span>
                <span class="meta-value">
                  {{ ticket.dispatch_reject_count }} 次 · {{ formatDateTime(ticket.created_at) }}
                </span>
              </div>
            </div>
          </div>
          <div class="detail-deadlines">
            <div class="meta-cell">
              <span class="meta-label">响应截止时间</span>
              <span
                data-testid="workorder-detail-response-deadline"
                :data-overdue="String(ticket.is_sla_overdue && ticket.overdue_stage === 'RESPONSE')"
                class="meta-value"
                :class="{ 'is-overdue-text': ticket.is_sla_overdue && ticket.overdue_stage === 'RESPONSE' }"
              >
                {{ formatResponseDeadline(ticket.response_deadline_at) }}
              </span>
            </div>
            <div class="meta-cell">
              <span class="meta-label">维修截止时间</span>
              <span
                data-testid="workorder-detail-repair-deadline"
                :data-overdue="String(ticket.is_sla_overdue && ticket.overdue_stage === 'REPAIR')"
                class="meta-value"
                :class="{ 'is-overdue-text': ticket.is_sla_overdue && ticket.overdue_stage === 'REPAIR' }"
              >
                {{ formatRepairDeadline(ticket.repair_deadline_at, ticket.status) }}
                <span
                  v-if="ticket.is_sla_overdue && ticket.overdue_stage === 'REPAIR' && ticket.repair_deadline_at"
                  class="is-overdue-text"
                  style="margin-left: 6px; font-size: 12px"
                >
                  {{ formatOverdueDuration(ticket.repair_deadline_at) }}
                </span>
              </span>
            </div>
          </div>
        </div>

        <div v-if="ticket.cancel_reason" class="status-note-box">
          <strong>撤销原因：</strong>{{ ticket.cancel_reason }}
          <span v-if="ticket.cancelled_at" class="cell-sub">
            · {{ formatDateTime(ticket.cancelled_at) }}
          </span>
        </div>

        <!-- 等待管理员人工复核通知 -->
        <div
          v-if="currentManualReviewReason"
          data-testid="workorder-manual-review-notice"
          class="manual-review-banner"
        >
          工单已进入「等待管理员人工复核」状态 · {{ currentManualReviewReason }}
        </div>
      </a-card>

      <div class="detail-workspace">
        <div class="detail-main">
          <TicketEvidenceAcceptanceCard
            ref="evidenceAcceptanceRef"
            :ticket="ticket"
            :ticket-id="ticketId"
            :view-generation="viewGeneration"
            :ticket-write-blocked="ticketWriteBlocked"
            :can-confirm-draft="canConfirmDraft"
            :can-accept-ticket="canAcceptTicket"
            :detail-stale="detailStale"
            :recovery-checking="recoveryChecking"
            :detail-loaded-seq="detailLoadedSeq"
            :last-retried-intent="lastRetriedIntent"
            @success="(msg) => { actionSuccessMessage = msg }"
            @clear-success="actionSuccessMessage = null"
            @open-draft-unavailable="draftUnavailableVisible = true"
          />
        </div>
        <TicketManagementSidebar
          :ticket="ticket"
          :ticket-id="ticketId"
          :view-generation="viewGeneration"
          :can-reassign-ticket="canReassignTicket"
          :can-review-resolve="canReviewResolve"
          :can-cancel-ticket="canCancelTicket"
          :last-retried-intent="lastRetriedIntent"
          @open-reassign="modalsRef?.openReassignDialog()"
          @success="(msg) => { actionSuccessMessage = msg }"
          @clear-success="actionSuccessMessage = null"
        />
      </div>

      <TicketHistorySection :ticket="ticket" />

      <TicketActionModals
        ref="modalsRef"
        :ticket="ticket"
        :ticket-id="ticketId"
        :view-generation="viewGeneration"
        :can-regrade-ticket="canRegradeTicket"
        :can-dispatch-ticket="canDispatchTicket"
        :can-reassign-ticket="canReassignTicket"
        :can-retry-ticket-intent="canRetryTicketIntent"
        :recovery-checking="recoveryChecking"
        :intent-summary="intentSummary"
        :last-retried-intent="lastRetriedIntent"
        :loading-candidates="loadingCandidates"
        :candidate-list="candidateList"
        :excluded-list="excludedList"
        @update:write-dialog-open="(val) => { writeDialogOpen = val }"
        @success="(msg) => { actionSuccessMessage = msg }"
        @clear-success="actionSuccessMessage = null"
        @retry-intent="retryTicketIntent"
        @reload-detail="loadDetail"
        @load-candidates="loadDispatchCandidates"
      />
    </template>
    <AccessibleModal v-model:visible="draftUnavailableVisible" title="无法恢复草稿" :render-to-body="false" @error="handleModalError">
      此草稿缺少完整候选数据，无法继续确认。请重新分析或人工报障；原草稿仍然存在。
      <template #footer><a-button type="primary" @click="draftUnavailableVisible = false">确定</a-button></template>
    </AccessibleModal>
  </div>
</template>

<style src="./ticket-detail.css"></style>
