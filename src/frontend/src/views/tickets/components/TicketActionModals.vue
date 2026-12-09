<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import TicketOperationRecovery from '@/components/TicketOperationRecovery.vue'
import { useTicketActions, type TicketAction } from '@/features/tickets/actions'
import { getNotEligibleReasonText, PRIORITY_META } from '@/shared/enums'
import type {
  DispatchCandidateItem,
  DispatchExcludedItem,
  FaultTicketDetailOut,
  PriorityCode,
} from '@/shared/types'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useTicketsStore } from '@/stores/tickets'
import {
  handleModalError,
  isTicketWriteBlocked,
  type RetriedIntentSignal,
} from '../ticketDetailHelpers'

const props = defineProps<{
  ticket: FaultTicketDetailOut
  ticketId: number
  viewGeneration: number
  canRegradeTicket: boolean
  canDispatchTicket: boolean
  canReassignTicket: boolean
  canRetryTicketIntent: boolean
  recoveryChecking: boolean
  intentSummary: string[]
  lastRetriedIntent: RetriedIntentSignal | null
  loadingCandidates: boolean
  candidateList: DispatchCandidateItem[]
  excludedList: DispatchExcludedItem[]
}>()

const emit = defineEmits<{
  'update:writeDialogOpen': [value: boolean]
  success: [message: string]
  'clear-success': []
  'retry-intent': []
  'reload-detail': []
  'load-candidates': [id: number]
}>()

const authStore = useAuthStore()
const ticketsStore = useTicketsStore()
const bannerStore = useErrorBannerStore()
const allowsTicketAction = useTicketActions(authStore)

let mounted = true
onBeforeUnmount(() => {
  mounted = false
})

function isSameContext(generation: number, expectedTicketId: number): boolean {
  return mounted && generation === props.viewGeneration && props.ticketId === expectedTicketId
}

function canStartTicketAction(action: TicketAction, now?: number): boolean {
  return !isTicketWriteBlocked(ticketsStore, props.ticketId) && allowsTicketAction(action, props.ticket, now)
}

const ticketIntent = computed(() => ticketsStore.ticketIntents[props.ticketId])
const recoverableOperation = computed(() => ticketsStore.recoverableOperations[props.ticketId])

// 管理员调级
const regradeSubmit = {
  isSubmitting: computed(() => ticketIntent.value?.kind === 'regrade' && ticketIntent.value.phase === 'inFlight'),
}
const regradeDialogVisible = ref(false)
const regradePriority = ref<PriorityCode>('P2')
const regradeReason = ref('')

// 派工 / 改派候选
const dispatchSubmit = {
  isSubmitting: computed(() => ticketIntent.value?.kind === 'dispatch' && ticketIntent.value.phase === 'inFlight'),
}
const dispatchDialogVisible = ref(false)
const dispatchCandidateId = ref<number | null>(null)
const dispatchRemark = ref('')
const dispatchOutcomeUnknown = computed(() => ticketIntent.value?.kind === 'dispatch' && ticketIntent.value.phase === 'unknown')

const reassignSubmit = {
  isSubmitting: computed(() => ticketIntent.value?.kind === 'reassign' && ticketIntent.value.phase === 'inFlight'),
}
const reassignDialogVisible = ref(false)
const reassignCandidateId = ref<number | null>(null)
const reassignReason = ref('')
const reassignEscalate = ref(false)
const writeDialogOpen = computed(() => regradeDialogVisible.value || dispatchDialogVisible.value || reassignDialogVisible.value)
const reassignOutcomeUnknown = computed(() => ticketIntent.value?.kind === 'reassign' && ticketIntent.value.phase === 'unknown')

const priorityOptions = computed(() =>
  (Object.keys(PRIORITY_META) as PriorityCode[]).map((code) => ({
    value: code,
    label: `${PRIORITY_META[code].code} ${PRIORITY_META[code].label}`,
  })),
)

watch(writeDialogOpen, (open) => {
  emit('update:writeDialogOpen', open)
}, { immediate: true, flush: 'sync' })

function resetTransientState(): void {
  regradeDialogVisible.value = false
  regradeReason.value = ''
  dispatchDialogVisible.value = false
  dispatchCandidateId.value = null
  dispatchRemark.value = ''
  reassignDialogVisible.value = false
  reassignCandidateId.value = null
  reassignReason.value = ''
  reassignEscalate.value = false
}

watch([() => props.ticketId, () => props.recoveryChecking], ([id, checking], [previousId]) => {
  if (id !== previousId || checking || recoverableOperation.value || !ticketsStore.operationNotices[id]) return
  regradeDialogVisible.value = false
  dispatchDialogVisible.value = false
  reassignDialogVisible.value = false
})

watch(() => authStore.sessionGeneration, resetTransientState, { flush: 'sync' })
watch(() => props.ticketId, resetTransientState, { flush: 'sync' })

watch(() => props.lastRetriedIntent, (signal) => {
  if (!signal) return
  dispatchDialogVisible.value = false
  reassignDialogVisible.value = false
  dispatchCandidateId.value = null
  dispatchRemark.value = ''
  reassignCandidateId.value = null
  reassignReason.value = ''
  reassignEscalate.value = false
  if (signal.kind === 'regrade') {
    regradeDialogVisible.value = false
    regradeReason.value = ''
  }
}, { flush: 'sync' })

function openRegradeDialog(): void {
  if (!props.canRegradeTicket || writeDialogOpen.value) return
  regradePriority.value = props.ticket.priority ?? 'P2'
  regradeReason.value = ''
  regradeDialogVisible.value = true
}

async function handleRegradeSubmit(): Promise<void> {
  const t = props.ticket
  if (!props.canRegradeTicket || regradeReason.value.trim().length === 0) return
  const expectedTicketId = t.id
  const generation = props.viewGeneration
  bannerStore.clear()
  emit('clear-success')
  try {
    await ticketsStore.regrade(
      expectedTicketId,
      { priority: regradePriority.value, reason: regradeReason.value.trim() },
    )
    if (!isSameContext(generation, expectedTicketId)) return
    regradeDialogVisible.value = false
    regradeReason.value = ''
    emit('success', `优先级已调整为 ${PRIORITY_META[regradePriority.value].label}，维修截止时间不变`)
  } catch {
    // 全局错误横幅及共享恢复提示处理
  }
}

function openDispatchDialog(): void {
  const t = props.ticket
  if (!canStartTicketAction('dispatch', Date.now()) || writeDialogOpen.value) return
  dispatchCandidateId.value = null
  dispatchRemark.value = ''
  dispatchDialogVisible.value = true
  emit('load-candidates', t.id)
}

async function handleDispatchSubmit(): Promise<void> {
  const t = props.ticket
  if (!canStartTicketAction('dispatch', Date.now()) || dispatchCandidateId.value === null) return
  const expectedTicketId = t.id
  const generation = props.viewGeneration
  const candidate = props.candidateList.find((c) => c.account_id === dispatchCandidateId.value)
  if (!candidate) return

  bannerStore.clear()
  emit('clear-success')
  try {
    await ticketsStore.dispatch(
      expectedTicketId,
      {
        technician_account_id: candidate.account_id,
        scope_authorization_id: candidate.scope_authorization_id,
        dispatch_mode: 'MANUAL',
        remark: dispatchRemark.value.trim() || null,
      },
    )
    if (!isSameContext(generation, expectedTicketId)) return
    dispatchDialogVisible.value = false
    emit('success', `已派工给 ${candidate.full_name}，账号 ${candidate.username}`)
  } catch {
    // 全局错误横幅及共享恢复提示处理
  }
}

function openReassignDialog(): void {
  const t = props.ticket
  if (!canStartTicketAction('reassign', Date.now()) || writeDialogOpen.value) return
  reassignCandidateId.value = null
  reassignReason.value = ''
  reassignEscalate.value = t.is_sla_overdue
  reassignDialogVisible.value = true
  emit('load-candidates', t.id)
}

async function handleReassignSubmit(): Promise<void> {
  const t = props.ticket
  if (!canStartTicketAction('reassign', Date.now())) return
  if (reassignCandidateId.value === null || reassignReason.value.trim().length === 0) return
  const expectedTicketId = t.id
  const generation = props.viewGeneration
  const candidate = props.candidateList.find((c) => c.account_id === reassignCandidateId.value)
  if (!candidate) return

  bannerStore.clear()
  emit('clear-success')
  try {
    await ticketsStore.reassign(
      expectedTicketId,
      {
        technician_account_id: candidate.account_id,
        scope_authorization_id: candidate.scope_authorization_id,
        reason: reassignReason.value.trim(),
        escalate: reassignEscalate.value,
      },
    )
    if (!isSameContext(generation, expectedTicketId)) return
    reassignDialogVisible.value = false
    reassignReason.value = ''
    emit('success', `已改派给 ${candidate.full_name}，账号 ${candidate.username}`)
  } catch {
    // 全局错误横幅及共享恢复提示处理
  }
}

defineExpose({
  openRegradeDialog,
  openDispatchDialog,
  openReassignDialog,
})
</script>

<template>
  <!-- 手工调级弹窗 (:teleported="false") -->
  <AccessibleModal v-model:visible="regradeDialogVisible" title="手工调整工单优先级" width="440px" :render-to-body="false" :mask-closable="!regradeSubmit.isSubmitting.value" :esc-to-close="!regradeSubmit.isSubmitting.value" :closable="!regradeSubmit.isSubmitting.value" @error="handleModalError">
    <template #default="{ popupContainer }">
      <TicketOperationRecovery v-if="regradeDialogVisible" :key="ticketId" :ticket-id="ticketId" />
      <a-alert v-if="ticketIntent?.kind === 'regrade' && ticketIntent.phase === 'unknown'" type="warning" :closable="false">
        调级结果未知。你也可以核对原始内容后原样重试。
        <div><div v-for="(line, index) in intentSummary" :key="index">{{ line }}</div></div>
        <a-button :disabled="!canRetryTicketIntent" @click="emit('retry-intent')">原样重试</a-button>
      </a-alert>
      <a-alert type="info" :closable="false" show-icon style="margin-bottom: 12px">
        郑州市令第 152 号规定 48 小时修复基线；本单以已记录的维修截止时间为准，调整优先级不会重置或顺延。
      </a-alert>
      <label class="form-field"><span class="filter-label">目标优先级</span><a-select v-model="regradePriority" :popup-container="popupContainer" :disabled="!canRegradeTicket"><a-option v-for="opt in priorityOptions" :key="opt.value" :value="opt.value">{{ opt.label }}</a-option></a-select></label>
      <label class="form-field" style="margin-top: 12px"><span class="filter-label">调级原因</span><a-textarea v-model="regradeReason" :disabled="!canRegradeTicket" placeholder="请填写优先级调整理由" /></label>
    </template>
    <template #footer>
      <a-button :disabled="regradeSubmit.isSubmitting.value" @click="regradeDialogVisible = false">取消</a-button>
      <a-button
        type="primary"
        :disabled="regradeReason.trim().length === 0 || !canRegradeTicket"
        @click="handleRegradeSubmit"
      >
        {{ regradeSubmit.isSubmitting.value ? '提交中...' : '确认调级' }}
      </a-button>
    </template>
  </AccessibleModal>

  <!-- 派工弹窗 (:teleported="false") -->
  <AccessibleModal v-model:visible="dispatchDialogVisible" title="指派区域授权维修员" width="480px" :render-to-body="false" :mask-closable="!dispatchSubmit.isSubmitting.value" :esc-to-close="!dispatchSubmit.isSubmitting.value" :closable="!dispatchSubmit.isSubmitting.value" @error="handleModalError">
    <template #default="{ popupContainer }">
      <TicketOperationRecovery v-if="dispatchDialogVisible" :key="ticketId" :ticket-id="ticketId" />
      <a-alert v-if="dispatchOutcomeUnknown" type="warning" :closable="false">
        派工结果未知。你也可以核对原始内容后原样重试。
        <div><div v-for="(line, index) in intentSummary" :key="index">{{ line }}</div></div>
        <a-button :disabled="!canRetryTicketIntent" @click="emit('retry-intent')">原样重试</a-button>
        <a-button :disabled="ticketsStore.loadingDetail || recoveryChecking" @click="emit('reload-detail')">刷新核对</a-button>
      </a-alert>
      <div v-if="loadingCandidates" class="evidence-empty">正在查询本区域合规维修员...</div>
      <template v-else>
        <label class="form-field"><span class="filter-label">选择维修员</span>
          <a-select :model-value="dispatchCandidateId ?? ''" :popup-container="popupContainer" :disabled="!canDispatchTicket" placeholder="请选择接单维修员" @change="(value) => { dispatchCandidateId = typeof value === 'number' ? value : null }">
            <a-option v-for="c in candidateList" :key="c.account_id" :value="c.account_id">{{ c.full_name }} · {{ c.username }} · 在途 {{ c.active_dispatch_count }}/{{ c.max_active_dispatch }} · 得分 {{ c.recommend_score.toFixed(2) }}</a-option>
            <a-option v-for="ex in excludedList" :key="`ex-${ex.account_id}`" :value="ex.account_id" disabled>{{ ex.full_name }} · {{ ex.username }} · {{ getNotEligibleReasonText(ex.reason) }}</a-option>
          </a-select>
        </label>
        <label class="form-field" style="margin-top: 12px"><span class="filter-label">派工备注</span><a-textarea v-model="dispatchRemark" :disabled="!canDispatchTicket" placeholder="可填写现场注意事项" /></label>
      </template>
    </template>
    <template #footer>
      <a-button :disabled="dispatchSubmit.isSubmitting.value" @click="dispatchDialogVisible = false">取消</a-button>
      <a-button
        type="primary"
        :disabled="dispatchCandidateId === null || !canDispatchTicket"
        @click="handleDispatchSubmit"
      >
        {{ dispatchSubmit.isSubmitting.value ? '派工中...' : '确认派工' }}
      </a-button>
    </template>
  </AccessibleModal>

  <!-- 改派 / 超时升级改派弹窗 (:teleported="false") -->
  <AccessibleModal v-model:visible="reassignDialogVisible" title="改派 / 超时升级改派" width="480px" :render-to-body="false" :mask-closable="!reassignSubmit.isSubmitting.value" :esc-to-close="!reassignSubmit.isSubmitting.value" :closable="!reassignSubmit.isSubmitting.value" @error="handleModalError">
    <template #default="{ popupContainer }">
      <TicketOperationRecovery v-if="reassignDialogVisible" :key="ticketId" :ticket-id="ticketId" />
      <a-alert v-if="reassignOutcomeUnknown" type="warning" :closable="false">
        改派结果未知。你也可以核对原始内容后原样重试。
        <div><div v-for="(line, index) in intentSummary" :key="index">{{ line }}</div></div>
        <a-button :disabled="!canRetryTicketIntent" @click="emit('retry-intent')">原样重试</a-button>
        <a-button :disabled="ticketsStore.loadingDetail || recoveryChecking" @click="emit('reload-detail')">刷新核对</a-button>
      </a-alert>
      <div v-if="loadingCandidates" class="evidence-empty">正在查询本区域合规维修员...</div>
      <template v-else>
        <label class="form-field"><span class="filter-label">选择新接单维修员</span>
          <a-select :model-value="reassignCandidateId ?? ''" :popup-container="popupContainer" :disabled="!canReassignTicket" placeholder="请选择接单维修员" @change="(value) => { reassignCandidateId = typeof value === 'number' ? value : null }">
            <a-option v-for="c in candidateList" :key="c.account_id" :value="c.account_id">{{ c.full_name }} · {{ c.username }} · 在途 {{ c.active_dispatch_count }}/{{ c.max_active_dispatch }}</a-option>
            <a-option v-for="ex in excludedList" :key="`ex-${ex.account_id}`" :value="ex.account_id" disabled>{{ ex.full_name }} · {{ ex.username }} · {{ getNotEligibleReasonText(ex.reason) }}</a-option>
          </a-select>
        </label>
        <a-checkbox v-model="reassignEscalate" :disabled="!canReassignTicket" style="margin-top: 12px">标记为超时/异常升级改派</a-checkbox>
        <label class="form-field" style="margin-top: 12px"><span class="filter-label">改派原因</span><a-textarea v-model="reassignReason" :disabled="!canReassignTicket" placeholder="请输入改派原因" /></label>
      </template>
    </template>
    <template #footer>
      <a-button :disabled="reassignSubmit.isSubmitting.value" @click="reassignDialogVisible = false">取消</a-button>
      <a-button
        status="warning"
        :disabled="reassignCandidateId === null || reassignReason.trim().length === 0 || !canReassignTicket"
        @click="handleReassignSubmit"
      >
        {{ reassignSubmit.isSubmitting.value ? '改派中...' : '确认改派' }}
      </a-button>
    </template>
  </AccessibleModal>
</template>
