<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Message } from '@arco-design/web-vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import { confirmAction } from '@/shared/confirm'
import { getDispatchCandidatesApi } from '@/api/dispatches'
import type { ReviewResolvePayload } from '@/api/operations'
import { getTicketDetailApi } from '@/api/tickets'
import AuthImage from '@/components/AuthImage.vue'
import PriorityTag from '@/components/PriorityTag.vue'
import StatusTag from '@/components/StatusTag.vue'
import TicketOperationRecovery from '@/components/TicketOperationRecovery.vue'
import { useTicketActions, type TicketAction } from '@/features/tickets/actions'
import {
  FAULT_TYPE_LABELS,
  getNotEligibleReasonText,
  MANUAL_NOTE_REQUIRED_FAULT_TYPES,
  PRIORITY_META,
  REVIEW_RESOLUTION_LABELS,
  ROLE_LABELS,
  SAFETY_CHECKLIST_ITEMS,
} from '@/shared/enums'
import { isApiError } from '@/shared/api'
import {
  formatConfidence,
  formatDateTime,
  formatFileSize,
  formatOverdueDuration,
  formatRepairDeadline,
  formatResponseDeadline,
  isDeadlinePast,
} from '@/shared/format'
import type {
  AcceptanceDecision,
  DispatchCandidateItem,
  DispatchExcludedItem,
  FaultEvidenceOut,
  FaultTicketOut,
  FaultTicketDetailOut,
  FaultType,
  PriorityCode,
  ReviewResolution,
  ReworkOrderOut,
} from '@/shared/types'
import { validateStaticImageFiles } from '@/shared/upload'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useTicketsStore } from '@/stores/tickets'
import { useInspectionStore } from '@/stores/inspection'
import { useUploadLimitsStore } from '@/shared/uploadLimits'
import { pinia } from '@/stores/pinia'

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()
const ticketsStore = useTicketsStore()
const bannerStore = useErrorBannerStore()
const uploadLimits = useUploadLimitsStore(pinia)
function loadUploadLimits(): void { void uploadLimits.load().catch(() => {}) }
onMounted(loadUploadLimits)
watch(() => authStore.token, (token) => { if (token) loadUploadLimits() })

function uploadLimitError(files: File[]): string | null {
  const limits = uploadLimits.limits
  if (!uploadLimits.canUpload || !limits) return '无法获取上传限制，请重试后上传'
  if (files.length > limits.max_files) return `最多选择 ${limits.max_files} 张图片`
  if (files.some((file) => file.size > limits.max_file_bytes)) return `单张图片不能超过 ${formatFileSize(limits.max_file_bytes)}`
  return null
}

const ticketId = computed<number>(() => Number(route.params.ticketId))
let viewGeneration = 0
onBeforeUnmount(() => {
  viewGeneration++
})
function isSameContext(generation: number, expectedTicketId: number): boolean {
  return generation === viewGeneration && ticketId.value === expectedTicketId
}
const ticket = computed<FaultTicketDetailOut | null>(() => {
  if (!ticketsStore.detail) return null
  return ticketsStore.detail.id === ticketId.value ? ticketsStore.detail : null
})

const allowsTicketAction = useTicketActions(authStore)

const loadError = ref<string | null>(null)
const actionSuccessMessage = ref<string | null>(null)

// 权限裁决统一走 actions.ts can()
const detailStale = computed(() => ticketsStore.staleTicketIds.includes(ticketId.value))
const ticketIntent = computed(() => ticketsStore.ticketIntents[ticketId.value])
const recoverableOperation = computed(() => ticketsStore.recoverableOperations[ticketId.value])
const recoveryChecking = computed(() => ticketsStore.checkingOperationIds.includes(ticketId.value))
const canRetryTicketIntent = computed(() => ticketIntent.value?.phase === 'unknown' &&
  Boolean(recoverableOperation.value) && !recoveryChecking.value && !ticketsStore.operationStorageError)
const intentLabels = { confirm: '确认工单', cancel: '撤销误报', regrade: '调整优先级', dispatch: '派工', reassign: '改派', acceptance: '验收', reviewResolve: '人工复核裁决' } as const
function unreachableIntent(intent: never): never {
  throw new Error(`未知工单操作：${String(intent)}`)
}
const intentSummary = computed((): string[] => {
  const intent = ticketIntent.value
  if (!intent) return []
  const empty = (value: string | null | undefined) => value || '未填写'
  const ids = (values: readonly number[] | undefined) => values?.join('、') || '无'
  switch (intent.kind) {
    case 'dispatch':
      return [`维修员账号 ID：${intent.payload.technician_account_id}；授权 ID：${intent.payload.scope_authorization_id}`, `派工方式：${intent.payload.dispatch_mode ?? '未指定'}；备注：${empty(intent.payload.remark)}`]
    case 'reassign':
      return [`维修员账号 ID：${intent.payload.technician_account_id}；授权 ID：${intent.payload.scope_authorization_id}`, `升级改派：${intent.payload.escalate ? '是' : '否'}；原因：${intent.payload.reason}`]
    case 'acceptance':
      return [`验收结论：${intent.payload.decision}；意见：${empty(intent.payload.comment)}`, `证据 ID：${ids(intent.payload.evidence_ids)}`]
    case 'cancel':
      return [`撤销原因：${intent.payload}`]
    case 'regrade':
      return [`目标优先级：${intent.payload.priority}；原因：${intent.payload.reason}`]
    case 'reviewResolve':
      return [`裁决：${intent.payload.resolution}；原因：${intent.payload.reason}`, `督促时间：${empty(intent.payload.urged_at)}；督促单位：${empty(intent.payload.urged_unit)}；证据 ID：${ids(intent.payload.urge_evidence_ids)}`]
    case 'confirm':
      return [`故障类型：${intent.payload.fault_type}；优先级覆盖：${empty(intent.payload.priority_override)}；安全标记：${intent.payload.safety_flag ? '是' : '否'}`, `标题：${empty(intent.payload.title)}；描述：${empty(intent.payload.description)}；人工说明：${empty(intent.payload.manual_note)}`, ...intent.payload.candidate_decisions.map((item) => `证据 ID：${item.evidence_id}；候选 ID：${item.candidate_id}；处置：${item.decision}；故障类型：${empty(item.fault_type)}；人工说明：${empty(item.manual_note)}`)]
  }
  return unreachableIntent(intent)
})
function isTicketWriteBlocked(id: number): boolean {
  return ticketsStore.operationStorageError || ticketsStore.staleTicketIds.includes(id) ||
    Boolean(ticketsStore.ticketIntents[id] || ticketsStore.recoverableOperations[id]) ||
    ticketsStore.checkingOperationIds.includes(id) || ticketsStore.writingTicketIds.includes(id)
}
const ticketWriteBlocked = computed(() => isTicketWriteBlocked(ticketId.value))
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

const isSlaOverdue = computed(() => {
  const t = ticket.value
  if (!t) return false
  if (t.is_sla_overdue) return true
  const responseStates = ['PENDING_DISPATCH', 'REWORK_PENDING_DISPATCH', 'DISPATCHED']
  const repairStates = [...responseStates, 'IN_REPAIR', 'MANUAL_REVIEW']
  return (responseStates.includes(t.status) && isDeadlinePast(t.response_deadline_at)) ||
    (repairStates.includes(t.status) && isDeadlinePast(t.repair_deadline_at))
})

const overdueStage = computed<'RESPONSE' | 'REPAIR'>(() => {
  const t = ticket.value
  if (!t) return 'REPAIR'
  if (t.overdue_stage) return t.overdue_stage
  if (['PENDING_DISPATCH', 'REWORK_PENDING_DISPATCH', 'DISPATCHED'].includes(t.status) && isDeadlinePast(t.response_deadline_at) && !isDeadlinePast(t.repair_deadline_at)) {
    return 'RESPONSE'
  }
  return 'REPAIR'
})

const hasReworkThresholdAlert = computed(() => {
  const t = ticket.value
  if (!t) return false
  return (
    t.status === 'MANUAL_REVIEW' ||
    t.rework_orders.some((rw) => rw.requires_manual_review)
  )
})

// AI 候选草稿编辑 / 确认
const confirmSubmit = { isSubmitting: computed(() => ticketIntent.value?.kind === 'confirm' && ticketIntent.value.phase === 'inFlight') }
const draftSaving = ref(false)
const draftUnavailableVisible = ref(false)
function handleModalError(error: unknown): void { console.error('打开工单弹窗失败', error); Message.error('弹窗打开失败，请重试') }
const draftTitle = ref('')
const draftFaultType = ref<FaultType>('LAMP_OUT')
const draftDescription = ref('')
const draftManualNote = ref('')
const draftSafetyFlag = ref(false)
const draftPriorityOverride = ref<PriorityCode | ''>('')

const draftRequiresManualNote = computed(() =>
  MANUAL_NOTE_REQUIRED_FAULT_TYPES.includes(draftFaultType.value),
)


// 撤销误报
const cancelSubmit = { isSubmitting: computed(() => ticketIntent.value?.kind === 'cancel' && ticketIntent.value.phase === 'inFlight') }
const cancelReason = ref('')
const cancelReasonInputRef = ref<{ focus: () => void } | null>(null)

// 管理员调级
const regradeSubmit = { isSubmitting: computed(() => ticketIntent.value?.kind === 'regrade' && ticketIntent.value.phase === 'inFlight') }
const regradeDialogVisible = ref(false)
const regradePriority = ref<PriorityCode>('P2')
const regradeReason = ref('')

// 派工 / 改派候选
const dispatchSubmit = { isSubmitting: computed(() => ticketIntent.value?.kind === 'dispatch' && ticketIntent.value.phase === 'inFlight') }
const dispatchDialogVisible = ref(false)
const dispatchCandidateId = ref<number | null>(null)
const dispatchRemark = ref('')
const dispatchOutcomeUnknown = computed(() => ticketIntent.value?.kind === 'dispatch' && ticketIntent.value.phase === 'unknown')

const reassignSubmit = { isSubmitting: computed(() => ticketIntent.value?.kind === 'reassign' && ticketIntent.value.phase === 'inFlight') }
const reassignDialogVisible = ref(false)
const reassignCandidateId = ref<number | null>(null)
const reassignReason = ref('')
const reassignEscalate = ref(false)
const writeDialogOpen = computed(() => regradeDialogVisible.value || dispatchDialogVisible.value || reassignDialogVisible.value)
const reassignOutcomeUnknown = computed(() => ticketIntent.value?.kind === 'reassign' && ticketIntent.value.phase === 'unknown')

const loadingCandidates = ref(false)
const candidateList = ref<DispatchCandidateItem[]>([])
const excludedList = ref<DispatchExcludedItem[]>([])

// 人工复核裁决
const resolvePreparing = ref(false)
const resolveSubmit = { isSubmitting: computed(() => resolvePreparing.value || (ticketIntent.value?.kind === 'reviewResolve' && ticketIntent.value.phase === 'inFlight')) }
const resolveResolution = ref<ReviewResolution | null>(null)
const resolveReason = ref('')
const resolveReasonInputRef = ref<{ focus: () => void } | null>(null)

// SPECIAL_CLOSE 督促留证（契约：urged_at 带时区 ISO、urged_unit ≤128、urge_evidence_ids ≥1）
const resolveUrgedAt = ref('')
const resolveUrgedUnit = ref('')
const pendingUrgeFiles = ref<File[]>([])
const uploadedUrgeEvidenceIds = computed(() => ticketsStore.getUploadedEvidence(ticketId.value, 'urge'))
const urgeEvidenceError = ref<string | null>(null)
const urgeEvidenceUploading = ref(false)
const urgeFileInputRef = ref<HTMLInputElement | null>(null)

const resolutionOptions: ReadonlyArray<{ value: ReviewResolution; label: string }> = [
  { value: 'APPROVE_REASSIGN', label: REVIEW_RESOLUTION_LABELS.APPROVE_REASSIGN },
  { value: 'SPECIAL_CLOSE', label: REVIEW_RESOLUTION_LABELS.SPECIAL_CLOSE },
  { value: 'TERMINATE_CANCEL', label: REVIEW_RESOLUTION_LABELS.TERMINATE_CANCEL },
]

const isSpecialClose = computed(() => resolveResolution.value === 'SPECIAL_CLOSE')

const canSubmitResolve = computed(() => {
  if (!canReviewResolve.value) return false
  if (resolveSubmit.isSubmitting.value || urgeEvidenceUploading.value || (pendingUrgeFiles.value.length > 0 && !uploadLimits.canUpload)) return false
  if (resolveResolution.value === null) return false
  const trimmed = resolveReason.value.trim()
  if (trimmed.length === 0) return false
  if (isSpecialClose.value) {
    if (trimmed.length < 10) return false
    const urgedAtMs = new Date(resolveUrgedAt.value).getTime()
    if (!resolveUrgedAt.value || Number.isNaN(urgedAtMs)) return false
    if (resolveUrgedUnit.value.trim().length === 0) return false
    if (uploadedUrgeEvidenceIds.value.length + pendingUrgeFiles.value.length === 0) return false
  }
  return true
})

// 互斥纪律（与后端一致）：非 SPECIAL_CLOSE 时三字段必须缺省，切换即清空防残留提交
watch(resolveResolution, (val) => {
  if (val !== 'SPECIAL_CLOSE') {
    clearUrgeFields()
  }
})

let urgeFileSelectionSeq = 0
let acceptFileSelectionSeq = 0
let loadDetailSeq = 0

function clearUrgeFields(): void {
  urgeFileSelectionSeq++
  resolveUrgedAt.value = ''
  resolveUrgedUnit.value = ''
  pendingUrgeFiles.value = []
  urgeEvidenceError.value = null
  if (urgeFileInputRef.value) {
    urgeFileInputRef.value.value = ''
  }
}

async function onUrgeFilesChange(event: Event): Promise<void> {
  if (!canReviewResolve.value || resolvePreparing.value) return
  const input = event.target as HTMLInputElement | null
  const files = input?.files ? Array.from(input.files) : []
  urgeEvidenceError.value = null
  if (files.length === 0) return

  const expectedTicketId = ticketId.value
  const generation = viewGeneration
  const session = authStore.sessionGeneration
  const selectionSeq = ++urgeFileSelectionSeq
  const combined = [...pendingUrgeFiles.value, ...files]
  const limitError = uploadLimitError(combined)
  if (limitError) { urgeEvidenceError.value = limitError; if (input) input.value = ''; return }
  const validation = await validateStaticImageFiles(combined)
  if (!isSameContext(generation, expectedTicketId) || session !== authStore.sessionGeneration || selectionSeq !== urgeFileSelectionSeq || !canReviewResolve.value) return
  if (!validation.valid) {
    urgeEvidenceError.value = validation.message || '图片校验未通过'
    if (input) input.value = ''
    return
  }

  pendingUrgeFiles.value = [...pendingUrgeFiles.value, ...files]
  if (input) input.value = ''
}

function removePendingUrgeFile(idx: number): void {
  urgeFileSelectionSeq++
  pendingUrgeFiles.value = pendingUrgeFiles.value.filter((_, i) => i !== idx)
  urgeEvidenceError.value = null
}

// 验收 & 返修
const acceptPreparing = ref(false)
const acceptSubmit = { isSubmitting: computed(() => acceptPreparing.value || (ticketIntent.value?.kind === 'acceptance' && ticketIntent.value.phase === 'inFlight')) }
const acceptDecision = ref<AcceptanceDecision | null>(null)
const acceptComment = ref('')
const lastReworkCreated = ref<ReworkOrderOut | null>(null)
const pendingAcceptFiles = ref<File[]>([])
const uploadedAcceptEvidenceIds = computed(() => ticketsStore.getUploadedEvidence(ticketId.value, 'acceptance'))
const acceptPhotoError = ref<string | null>(null)
const acceptPhotoUploading = ref(false)
const acceptFileInputRef = ref<HTMLInputElement | null>(null)

const canSubmitAcceptance = computed(() => {
  if (!canAcceptTicket.value) return false
  if (acceptSubmit.isSubmitting.value || acceptPhotoUploading.value || (pendingAcceptFiles.value.length > 0 && !uploadLimits.canUpload)) return false
  if (acceptDecision.value === null) return false
  if (acceptDecision.value === 'REJECTED' && acceptComment.value.trim().length === 0) return false
  return true
})

// 证据分类对照
const preRepairEvidences = computed<FaultEvidenceOut[]>(() =>
  (ticket.value?.evidences ?? []).filter(
    (ev) => ev.evidence_type === 'INSPECTION_PHOTO' || ev.evidence_type === 'ANNOTATED_PHOTO',
  ),
)

const postRepairEvidences = computed<FaultEvidenceOut[]>(() =>
  (ticket.value?.evidences ?? []).filter(
    (ev) => ev.evidence_type === 'REPAIR_PHOTO' || ev.evidence_type === 'ACCEPTANCE_PHOTO',
  ),
)

const faultTypeOptions = computed(() =>
  (Object.keys(FAULT_TYPE_LABELS) as FaultType[]).map((code) => ({
    value: code,
    label: FAULT_TYPE_LABELS[code],
  })),
)

const priorityOptions = computed(() =>
  (Object.keys(PRIORITY_META) as PriorityCode[]).map((code) => ({
    value: code,
    label: `${PRIORITY_META[code].code} ${PRIORITY_META[code].label}`,
  })),
)

async function confirmDialog(
  message: string,
  title: string,
  confirmButtonText = '确认',
  preserveAcceptedOnNavigation = false,
): Promise<boolean> {
  return confirmAction({ title, content: message, okText: confirmButtonText, cancelText: '取消', ...(preserveAcceptedOnNavigation ? { preserveAcceptedOnNavigation } : {}) })
}

function syncDraftFromTicket(detail: FaultTicketOut): void {
  draftTitle.value = detail.title
  draftFaultType.value = detail.fault_type
  draftDescription.value = detail.description ?? ''
  draftManualNote.value = ''
  draftSafetyFlag.value = false
  draftPriorityOverride.value = ''
}

function resetTransientForms(): void {
  acceptFileSelectionSeq++
  loadDetailSeq++
  draftUnavailableVisible.value = false
  draftSaving.value = false
  loadError.value = null
  actionSuccessMessage.value = null
  cancelReason.value = ''
  regradeDialogVisible.value = false
  regradeReason.value = ''
  dispatchDialogVisible.value = false
  loadingCandidates.value = false
  candidateList.value = []
  excludedList.value = []
  dispatchCandidateId.value = null
  dispatchRemark.value = ''
  reassignDialogVisible.value = false
  reassignCandidateId.value = null
  reassignReason.value = ''
  reassignEscalate.value = false
  resolveResolution.value = null
  resolveReason.value = ''
  acceptDecision.value = null
  acceptComment.value = ''
  lastReworkCreated.value = null
  pendingAcceptFiles.value = []
  acceptPhotoError.value = null
  acceptPhotoUploading.value = false
  urgeEvidenceUploading.value = false
  acceptPreparing.value = false
  resolvePreparing.value = false
}

async function loadDetail(): Promise<void> {
  if (!Number.isFinite(ticketId.value) || ticketId.value <= 0) {
    loadError.value = '无效的工单编号'
    return
  }
  const generation = viewGeneration
  const expectedTicketId = ticketId.value
  const session = authStore.sessionGeneration
  const request = ++loadDetailSeq
  const isCurrent = () => request === loadDetailSeq && session === authStore.sessionGeneration && isSameContext(generation, expectedTicketId)
  loadError.value = null
  try {
    const detail = await ticketsStore.fetchDetail(expectedTicketId)
    if (!isCurrent()) return
    syncDraftFromTicket(detail)
  } catch (err: unknown) {
    if (!isCurrent()) return
    if (isApiError(err)) {
      loadError.value = err.error.message || '加载工单详情失败'
    } else {
      loadError.value = '加载工单详情失败'
    }
  }
}

watch([ticketId, recoveryChecking], ([id, checking], [previousId]) => {
  if (id !== previousId || checking || recoverableOperation.value || !ticketsStore.operationNotices[id]) return
  regradeDialogVisible.value = false
  dispatchDialogVisible.value = false
  reassignDialogVisible.value = false
  if (ticket.value && !detailStale.value) syncDraftFromTicket(ticket.value)
})

watch(() => authStore.sessionGeneration, () => {
  viewGeneration++
  clearUrgeFields()
  resetTransientForms()
}, { flush: 'sync' })

watch(
  () => route.params.ticketId,
  () => {
    viewGeneration++
    clearUrgeFields()
    resetTransientForms()
    void loadDetail()
  },
  { immediate: true },
)

async function handleSaveDraft(): Promise<void> {
  const t = ticket.value
  if (!t || !canStartTicketAction('confirm', Date.now()) || draftSaving.value || draftTitle.value.trim().length === 0) return
  if (draftRequiresManualNote.value && draftManualNote.value.trim().length === 0) return
  const expectedTicketId = t.id
  const generation = viewGeneration
  bannerStore.clear()
  actionSuccessMessage.value = null
  draftSaving.value = true
  try {
    const detail = await ticketsStore.updateDraft(expectedTicketId, {
      title: draftTitle.value.trim(),
      fault_type: draftFaultType.value,
      description: draftDescription.value.trim() || null,
      manual_note: draftManualNote.value.trim() || null,
    })
    if (!isSameContext(generation, expectedTicketId)) return
    syncDraftFromTicket(detail)
    actionSuccessMessage.value = '草稿修改已保存'
  } catch {
    // 全局错误横幅处理
  } finally {
    if (isSameContext(generation, expectedTicketId)) draftSaving.value = false
  }
}

async function handleConfirmDraft(): Promise<void> {
  const t = ticket.value
  if (!t || !canStartTicketAction('confirm', Date.now())) return
  const evidences = t.evidences.filter((ev) => ev.ai_result_json !== null)
  if (t.evidences.some((ev) => ev.analysis_id !== null && !ev.ai_result_json) ||
      !evidences.some((ev) => (ev.ai_result_json?.candidates.length ?? 0) > 0)) {
    draftUnavailableVisible.value = true
    return
  }
  const inspection = useInspectionStore()
  const generation = viewGeneration
  if (inspection.files.length || inspection.hasAnalyzed || inspection.description.trim()) {
    const ok = await confirmDialog('继续将替换巡查页面当前未提交的内容，是否继续？', '恢复草稿')
    if (!ok || !isSameContext(generation, t.id) || !canStartTicketAction('confirm', Date.now())) return
  }
  inspection.resumeDraft(t, evidences)
  await router.push('/inspection/new')
}

function focusCancelReason(): void {
  if (!canStartTicketAction('cancel', Date.now())) return
  void nextTick(() => {
    cancelReasonInputRef.value?.focus()
  })
}

async function handleCancelConfirm(): Promise<void> {
  const t = ticket.value
  if (!t || !canStartTicketAction('cancel', Date.now()) || cancelReason.value.trim().length === 0) return
  const expectedTicketId = t.id
  const generation = viewGeneration
  const reason = cancelReason.value.trim()
  const ok = await confirmDialog(
    '撤销后该点位释放重复报障限制，可重新报障。确认撤销本工单？',
    '确认撤销误报',
    '确认撤销',
  )
  if (!ok || !isSameContext(generation, expectedTicketId) || !canStartTicketAction('cancel', Date.now())) return

  bannerStore.clear()
  actionSuccessMessage.value = null
  try {
    await ticketsStore.cancel(expectedTicketId, reason)
    if (!isSameContext(generation, expectedTicketId)) return
    cancelReason.value = ''
    actionSuccessMessage.value = '工单已撤销（CANCELLED），点位防重限制已释放'
  } catch {
    // 全局错误横幅及共享恢复提示处理
  }
}

function openRegradeDialog(): void {
  if (!ticket.value || !canRegradeTicket.value || writeDialogOpen.value) return
  regradePriority.value = ticket.value.priority ?? 'P2'
  regradeReason.value = ''
  regradeDialogVisible.value = true
}

async function handleRegradeSubmit(): Promise<void> {
  const t = ticket.value
  if (!t || !canRegradeTicket.value || regradeReason.value.trim().length === 0) return
  const expectedTicketId = t.id
  const generation = viewGeneration
  bannerStore.clear()
  actionSuccessMessage.value = null
  try {
    await ticketsStore.regrade(
      expectedTicketId,
      { priority: regradePriority.value, reason: regradeReason.value.trim() },
    )
    if (!isSameContext(generation, expectedTicketId)) return
    regradeDialogVisible.value = false
    regradeReason.value = ''
    actionSuccessMessage.value = `优先级已调整为 ${regradePriority.value}（维修截止时间不变）`
  } catch {
    // 全局错误横幅及共享恢复提示处理
  }
}

let candidateRequest = 0
async function loadDispatchCandidates(id: number): Promise<void> {
  const generation = viewGeneration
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

function openDispatchDialog(): void {
  const t = ticket.value
  if (!t || !canStartTicketAction('dispatch', Date.now()) || writeDialogOpen.value) return
  dispatchCandidateId.value = null
  dispatchRemark.value = ''
  dispatchDialogVisible.value = true
  void loadDispatchCandidates(t.id)
}

async function handleDispatchSubmit(): Promise<void> {
  const t = ticket.value
  if (!t || !canStartTicketAction('dispatch', Date.now()) || dispatchCandidateId.value === null) return
  const expectedTicketId = t.id
  const generation = viewGeneration
  const candidate = candidateList.value.find((c) => c.account_id === dispatchCandidateId.value)
  if (!candidate) return

  bannerStore.clear()
  actionSuccessMessage.value = null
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
    actionSuccessMessage.value = `已派工给 ${candidate.full_name}（${candidate.username}）`
  } catch {
    // 全局错误横幅及共享恢复提示处理
  }
}

async function retryTicketIntent(): Promise<void> {
  const intent = ticketIntent.value
  if (!intent || !canRetryTicketIntent.value) return
  const expectedTicketId = ticketId.value
  const generation = viewGeneration
  const kind = intent.kind
  bannerStore.clear()
  actionSuccessMessage.value = null
  try {
    const result = await ticketsStore.retryTicketIntent(expectedTicketId)
    if (!isSameContext(generation, expectedTicketId)) return
    dispatchDialogVisible.value = false
    reassignDialogVisible.value = false
    dispatchCandidateId.value = null
    dispatchRemark.value = ''
    reassignCandidateId.value = null
    reassignReason.value = ''
    reassignEscalate.value = false
    if (kind === 'cancel') cancelReason.value = ''
    if (kind === 'regrade') {
      regradeDialogVisible.value = false
      regradeReason.value = ''
    }
    if (kind === 'reviewResolve') {
      resolveResolution.value = null
      resolveReason.value = ''
      clearUrgeFields()
    }
    if (kind === 'acceptance' && result && 'rework_order' in result) {
      lastReworkCreated.value = result.rework_order ?? null
      acceptDecision.value = null
      acceptComment.value = ''
      pendingAcceptFiles.value = []
    }
    actionSuccessMessage.value = '原操作已确认完成，请核对工单详情'
  } catch {
    // 保留共享意图，由原 payload 和 key 继续重试。
  }
}

function openReassignDialog(): void {
  const t = ticket.value
  if (!t || !canStartTicketAction('reassign', Date.now()) || writeDialogOpen.value) return
  reassignCandidateId.value = null
  reassignReason.value = ''
  reassignEscalate.value = isSlaOverdue.value
  reassignDialogVisible.value = true
  void loadDispatchCandidates(t.id)
}

async function handleReassignSubmit(): Promise<void> {
  const t = ticket.value
  if (!t || !canStartTicketAction('reassign', Date.now())) return
  if (reassignCandidateId.value === null || reassignReason.value.trim().length === 0) return
  const expectedTicketId = t.id
  const generation = viewGeneration
  const candidate = candidateList.value.find((c) => c.account_id === reassignCandidateId.value)
  if (!candidate) return

  bannerStore.clear()
  actionSuccessMessage.value = null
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
    actionSuccessMessage.value = `已改派给 ${candidate.full_name}（${candidate.username}）`
  } catch {
    // 全局错误横幅及共享恢复提示处理
  }
}

function focusResolveSection(): void {
  if (!canReviewResolve.value) return
  void nextTick(() => {
    resolveReasonInputRef.value?.focus()
  })
}

async function handleReviewResolve(): Promise<void> {
  const t = ticket.value
  if (!t || !canSubmitResolve.value || resolveResolution.value === null) return
  const submission = captureEvidenceSubmission(t)
  const files = [...pendingUrgeFiles.value]
  const chosen = resolveResolution.value
  const uploadsEvidence = chosen === 'SPECIAL_CLOSE' && files.length > 0
  const reasonText = resolveReason.value.trim()
  const urgedAtValue = resolveUrgedAt.value
  const urgedUnitValue = resolveUrgedUnit.value.trim()
  const existingUrgeIds = [...uploadedUrgeEvidenceIds.value]

  resolvePreparing.value = true
  try {
    const ok = await confirmDialog(
      `确认执行人工复核裁决「${REVIEW_RESOLUTION_LABELS[chosen]}」？`,
      '确认复核裁决',
      '确认裁决',
      uploadsEvidence,
    )
    if (!ok || !submission.sessionCurrent() || (!uploadsEvidence && !submission.viewCurrent())) return

    if (submission.viewCurrent()) {
      bannerStore.clear()
      actionSuccessMessage.value = null
    }
    let urgeIds = existingUrgeIds
    if (uploadsEvidence) {
      const uploadedIds = await uploadEvidenceFiles(submission, files, 'urge')
      if (uploadedIds.length === 0) return
      urgeIds = [...existingUrgeIds, ...uploadedIds]
      if (ticketsStore.staleTicketIds.includes(submission.id)) {
        if (submission.viewCurrent()) actionSuccessMessage.value = '证据上传成功，请重新加载后继续提交复核裁决'
        return
      }
    }
    const payload: ReviewResolvePayload = { resolution: chosen, reason: reasonText }
    if (chosen === 'SPECIAL_CLOSE') {
      // datetime-local 为本地时间，toISOString 输出带 Z 的 UTC，满足带时区契约（naive → 422）
      payload.urged_at = new Date(urgedAtValue).toISOString()
      payload.urged_unit = urgedUnitValue
      payload.urge_evidence_ids = urgeIds
    }
    if (uploadsEvidence) {
      const original = await readSubmissionTicket(submission)
      if (!allowsEvidenceSubmission('review-resolve', submission, original)) return
    } else if (!canStartTicketAction('review-resolve', Date.now())) return
    await ticketsStore.reviewResolve(submission.id, payload)
    if (!submission.viewCurrent()) return
    resolveResolution.value = null
    resolveReason.value = ''
    clearUrgeFields()
    actionSuccessMessage.value = '管理员人工复核裁决已完成'
  } catch {
    // 全局错误横幅及共享恢复提示处理
  } finally {
    if (submission.viewCurrent()) resolvePreparing.value = false
  }
}

function selectAcceptDecision(decision: AcceptanceDecision): void {
  if (!canStartTicketAction('acceptance', Date.now()) || acceptPreparing.value) return
  acceptDecision.value = decision
}

async function onAcceptanceFilesChange(event: Event): Promise<void> {
  if (!canStartTicketAction('acceptance', Date.now()) || acceptPreparing.value) return
  const input = event.target as HTMLInputElement | null
  const files = input?.files ? Array.from(input.files) : []
  acceptPhotoError.value = null
  if (files.length === 0) return

  const expectedTicketId = ticketId.value
  const generation = viewGeneration
  const session = authStore.sessionGeneration
  const selectionSeq = ++acceptFileSelectionSeq
  const combined = [...pendingAcceptFiles.value, ...files]
  const limitError = uploadLimitError(combined)
  if (limitError) { acceptPhotoError.value = limitError; if (input) input.value = ''; return }
  const validation = await validateStaticImageFiles(combined)
  if (!isSameContext(generation, expectedTicketId) || session !== authStore.sessionGeneration || selectionSeq !== acceptFileSelectionSeq || !canStartTicketAction('acceptance', Date.now())) return
  if (!validation.valid) {
    acceptPhotoError.value = validation.message || '图片校验未通过'
    if (input) input.value = ''
    return
  }

  pendingAcceptFiles.value = [...pendingAcceptFiles.value, ...files]
  if (input) input.value = ''
}

function removePendingAcceptFile(idx: number): void {
  acceptFileSelectionSeq++
  pendingAcceptFiles.value = pendingAcceptFiles.value.filter((_, i) => i !== idx)
  acceptPhotoError.value = null
}

function captureEvidenceSubmission(source: FaultTicketDetailOut) {
  const id = source.id
  const generation = viewGeneration
  const session = authStore.sessionGeneration
  return {
    id,
    sessionCurrent: () => session === authStore.sessionGeneration,
    viewCurrent: () => session === authStore.sessionGeneration && isSameContext(generation, id),
  }
}

type EvidenceSubmission = ReturnType<typeof captureEvidenceSubmission>

async function readSubmissionTicket(submission: EvidenceSubmission): Promise<FaultTicketDetailOut | null> {
  if (!submission.sessionCurrent() || isTicketWriteBlocked(submission.id)) return null
  if (submission.viewCurrent() && ticket.value) return ticket.value
  return getTicketDetailApi(submission.id, { metaFlags: { skipGlobalErrorBanner: true } })
}

function allowsEvidenceSubmission(action: 'acceptance' | 'review-resolve', submission: EvidenceSubmission, original: FaultTicketDetailOut | null): boolean {
  return submission.sessionCurrent() && original?.id === submission.id && !isTicketWriteBlocked(submission.id) &&
    allowsTicketAction(action, original, Date.now())
}

async function uploadEvidenceFiles(submission: EvidenceSubmission, files: File[], purpose: 'acceptance' | 'urge'): Promise<number[]> {
  const acceptance = purpose === 'acceptance'
  const action = acceptance ? 'acceptance' : 'review-resolve'
  const error = acceptance ? acceptPhotoError : urgeEvidenceError
  const uploading = acceptance ? acceptPhotoUploading : urgeEvidenceUploading
  const pending = acceptance ? pendingAcceptFiles : pendingUrgeFiles
  const input = acceptance ? acceptFileInputRef : urgeFileInputRef
  const getSelectionVersion = () => acceptance ? acceptFileSelectionSeq : urgeFileSelectionSeq
  const selection = getSelectionVersion()
  const ownsSelection = () => submission.viewCurrent() && selection === getSelectionVersion()
  if (submission.viewCurrent()) uploading.value = true
  try {
    const validation = await validateStaticImageFiles(files)
    if (!validation.valid) {
      if (ownsSelection()) error.value = validation.message || '图片校验未通过'
      return []
    }
    const original = await readSubmissionTicket(submission)
    if (!allowsEvidenceSubmission(action, submission, original)) return []
    const uploaded = await ticketsStore.uploadEvidence(submission.id, files, 'ACCEPTANCE_PHOTO', purpose)
    if (!submission.sessionCurrent()) return []
    if (submission.viewCurrent()) {
      pending.value = pending.value.filter((file) => !files.includes(file))
      if (ownsSelection() && input.value) input.value.value = ''
    }
    return uploaded.map((ev) => ev.id)
  } catch (failure) {
    if (submission.viewCurrent() && isApiError(failure) && failure.httpStatus !== 401) {
      bannerStore.showFromApiError(failure)
    }
    return []
  } finally {
    if (submission.viewCurrent()) uploading.value = false
  }
}

async function handleManualUploadAcceptPhotos(): Promise<void> {
  const t = ticket.value
  if (!t || !canStartTicketAction('acceptance', Date.now()) || acceptPreparing.value || acceptPhotoUploading.value || pendingAcceptFiles.value.length === 0) return
  const submission = captureEvidenceSubmission(t)
  const files = [...pendingAcceptFiles.value]
  bannerStore.clear()
  try {
    const uploadedIds = await uploadEvidenceFiles(submission, files, 'acceptance')
    if (!submission.viewCurrent() || uploadedIds.length === 0) return
    actionSuccessMessage.value = '验收照片上传成功'
  } catch {
    // 校验提示或全局错误横幅处理
  }
}

async function handleSubmitAcceptance(): Promise<void> {
  const t = ticket.value
  if (!t || !canSubmitAcceptance.value || !canStartTicketAction('acceptance', Date.now()) || acceptDecision.value === null) return
  const submission = captureEvidenceSubmission(t)
  const files = [...pendingAcceptFiles.value]
  const decision = acceptDecision.value
  const comment = acceptComment.value.trim() || null
  const existingAcceptIds = [...uploadedAcceptEvidenceIds.value]
  acceptPreparing.value = true

  try {
    if (decision === 'APPROVED') {
      const ok = await confirmDialog(
        '通过后工单将关闭，不可再次返修，是否确认验收通过？',
        '确认验收通过',
        '确认通过',
        files.length > 0,
      )
      if (!ok || !submission.sessionCurrent() || (files.length === 0 && !submission.viewCurrent())) return
    }

    if (submission.viewCurrent()) {
      bannerStore.clear()
      actionSuccessMessage.value = null
      lastReworkCreated.value = null
    }
    let acceptIds = existingAcceptIds
    if (files.length > 0) {
      const uploadedIds = await uploadEvidenceFiles(submission, files, 'acceptance')
      if (uploadedIds.length === 0) return
      acceptIds = [...existingAcceptIds, ...uploadedIds]
      if (ticketsStore.staleTicketIds.includes(submission.id)) {
        if (submission.viewCurrent()) actionSuccessMessage.value = '照片上传成功，请重新加载后继续提交验收'
        return
      }
    }
    if (files.length > 0) {
      const original = await readSubmissionTicket(submission)
      if (!allowsEvidenceSubmission('acceptance', submission, original)) return
    } else if (!canStartTicketAction('acceptance', Date.now())) return
    const res = await ticketsStore.submitAcceptance(submission.id, {
      decision,
      comment,
      evidence_ids: acceptIds.length > 0 ? acceptIds : undefined,
    })
    if (!submission.viewCurrent()) return
    if (res.decision === 'REJECTED' && res.rework_order) {
      lastReworkCreated.value = res.rework_order
    }
    acceptDecision.value = null
    acceptComment.value = ''
    actionSuccessMessage.value =
      decision === 'APPROVED' ? '验收已通过，工单已关闭（CLOSED）' : '已驳回返修'
  } catch {
    // 全局错误横幅及共享恢复提示处理
  } finally {
    if (submission.viewCurrent()) acceptPreparing.value = false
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
        此工单的「{{ intentLabels[ticketIntent.kind] }}」正在提交，暂不可执行其他写操作。离开页面后操作仍会继续，返回本工单可查看结果。
      </template>
      <template v-else>
        此工单的「{{ intentLabels[ticketIntent.kind] }}」结果未知。你可以查询结果或主动弃用，也可以核对下方原始内容后原样重试。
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
            <a-tag v-if="isSlaOverdue" data-testid="workorder-sla-overdue-badge" :data-overdue-stage="overdueStage" color="red" size="small">SLA 已超时（{{ overdueStage === 'RESPONSE' ? '响应' : '维修' }}）</a-tag>
          </div>
          <div class="detail-actions-inline">
            <a-button
              v-if="canRegradeTicket"
              
              
              @click="openRegradeDialog"
            >
              手工调级
            </a-button>
            <a-button
              v-if="canDispatchTicket"
              
              type="primary"
              @click="openDispatchDialog"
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
                  <span v-if="ticket.point_code" class="cell-sub">（{{ ticket.point_code }}）</span>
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
                <span class="meta-value">{{ ticket.report_source }}</span>
              </div>
              <div class="meta-cell">
                <span class="meta-label">返修次数</span>
                <span class="meta-value">
                  <span data-testid="workorder-detail-rework-count">{{ ticket.rework_count }}</span>
                  <a-tag v-if="hasReworkThresholdAlert" color="red" size="small" style="margin-left: 8px">已达返修阈值，本单需管理员强制复核</a-tag>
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
                  v-if="isSlaOverdue && overdueStage === 'REPAIR' && ticket.repair_deadline_at"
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
            （{{ formatDateTime(ticket.cancelled_at) }}）
          </span>
        </div>

        <!-- 等待管理员人工复核通知（所有角色可见） -->
        <div
          v-if="ticket.status === 'MANUAL_REVIEW'"
          data-testid="workorder-manual-review-notice"
          class="manual-review-banner"
        >
          工单已进入「等待管理员人工复核」状态（{{ ticket.manual_review_reason || '返修次数达阈值或多次异常' }}）
        </div>
      </a-card>

      <div class="detail-workspace">
        <div class="detail-main">
          <div class="workspace-heading">
            <h2>证据与现场处置</h2>
            <p>核对报障与维修影像，完成当前工单的现场处置。</p>
          </div>
          <!-- AI 候选草稿人工确认 / 编辑（仅 AI_CANDIDATE_PENDING 且具备 confirm 权限） -->
          <a-card v-if="ticket.status === 'AI_CANDIDATE_PENDING' && canConfirmDraft">
            <h3 class="section-heading">AI 候选草稿人工确认与编辑</h3>

            <a-alert type="info" :closable="false" show-icon style="margin-bottom: 12px">
              AI 候选仅作辅助提示，须由巡查员核对故障类型与现场情况后确认立单；确认后计算维修截止时间，以工单记录为准。
            </a-alert>

            <div v-if="ticket.evidences.length > 0" class="draft-evidences-grid">
              <div v-for="ev in ticket.evidences" :key="ev.id" class="draft-evidence-card">
                <AuthImage
                  :evidence-id="ev.id"
                  :variant="ev.annotated_url ? 'annotated' : 'raw'"
                  :alt="`AI 候选证据 #${ev.id}`"
                  aspect-ratio="4 / 3"
                />
                <div v-if="ev.ai_is_baseline_mode" class="baseline-note">
                  当前为基线视觉模式（confidence ≤ 0.65），请重点人工核对
                </div>
                <div v-if="ev.ai_result_json" class="draft-ai-summary">
                  <div class="cell-sub">{{ ev.ai_result_json.disclaimer }}</div>
                  <div
                    v-for="cand in ev.ai_result_json.candidates"
                    :key="cand.candidate_id"
                    class="draft-cand-row"
                  >
                    <a-tag :color="cand.is_fault_candidate ? 'red' : 'gray'" size="small">{{ cand.is_fault_candidate ? (cand.candidate_fault_type ? FAULT_TYPE_LABELS[cand.candidate_fault_type] : cand.raw_class) : '正常参照' }}</a-tag>
                    <span>置信度 {{ formatConfidence(cand.fused_confidence) }}</span>
                    <span class="cell-sub">{{ cand.diagnostic_summary }}</span>
                  </div>
                </div>
              </div>
            </div>

            <div class="form-grid" style="margin-top: 12px">
              <label class="form-field"><span class="filter-label">工单标题（必填）</span><a-input v-model="draftTitle" placeholder="请输入工单标题" /></label>

              <label class="form-field"><span class="filter-label">故障类型</span><a-select v-model="draftFaultType"><a-option v-for="opt in faultTypeOptions" :key="opt.value" :value="opt.value">{{ opt.label }}</a-option></a-select></label>
            </div>

            <label class="form-field" style="margin-top: 10px"><span class="filter-label">现场补充描述</span><a-textarea v-model="draftDescription" placeholder="可补充现场位置、灯杆状况等说明" /></label>

            <label v-if="draftRequiresManualNote" class="form-field" style="margin-top: 10px"><span class="filter-label" style="color: var(--tomori-danger)">人工判定依据（改为「闪烁 / 电气安全隐患」时必填）</span><a-textarea v-model="draftManualNote" placeholder="请填写人工现场观察依据（必填）" /></label>

            <p class="cell-sub">请先保存本页草稿修改，再进入巡查页逐条处置；未保存的修改不会带入。</p>
            <div class="form-actions-row">
              <a-button
                
                
                :disabled="!canConfirmDraft || draftSaving || confirmSubmit.isSubmitting.value || draftTitle.trim().length === 0 || (draftRequiresManualNote && draftManualNote.trim().length === 0)"
                @click="handleSaveDraft"
              >
                {{ draftSaving ? '保存中...' : '保存草稿修改' }}
              </a-button>
              <a-button
                
                type="primary"
                :disabled="!canConfirmDraft"
                @click="handleConfirmDraft"
              >
                逐条处置候选
              </a-button>
            </div>
          </a-card>

          <!-- 巡查员验收与证据对照（H 组锚点） -->
          <a-card>
            <h3 class="section-heading">维修前后证据对照与验收</h3>

            <div data-testid="accept-evidence-compare" class="evidence-compare-grid">
              <div class="evidence-column">
                <div class="evidence-col-title">巡查 / 报障前证据（INSPECTION_PHOTO / ANNOTATED_PHOTO）</div>
                <div v-if="preRepairEvidences.length === 0" class="evidence-empty">暂无巡查证据图</div>
                <div v-else class="evidence-thumb-list">
                  <div v-for="ev in preRepairEvidences" :key="ev.id" class="evidence-thumb-card">
                    <AuthImage :evidence-id="ev.id" variant="raw" :alt="`巡查原图 #${ev.id}`" aspect-ratio="4 / 3" />
                    <div class="cell-sub" style="margin-top: 4px">
                      {{ ev.evidence_type }} · #{{ ev.id }} · {{ formatDateTime(ev.created_at) }}
                    </div>
                    <AuthImage
                      v-if="ev.annotated_url"
                      :evidence-id="ev.id"
                      variant="annotated"
                      :alt="`AI 标注图 #${ev.id}`"
                      aspect-ratio="4 / 3"
                      style="margin-top: 6px"
                    />
                  </div>
                </div>
              </div>

              <div class="evidence-column">
                <div class="evidence-col-title">维修后 / 验收证据（REPAIR_PHOTO / ACCEPTANCE_PHOTO）</div>
                <div v-if="postRepairEvidences.length === 0" class="evidence-empty">暂无维修后或验收照片</div>
                <div v-else class="evidence-thumb-list">
                  <div v-for="ev in postRepairEvidences" :key="ev.id" class="evidence-thumb-card">
                    <AuthImage :evidence-id="ev.id" variant="raw" :alt="`维修验收图 #${ev.id}`" aspect-ratio="4 / 3" />
                    <div class="cell-sub" style="margin-top: 4px">
                      {{ ev.evidence_type }} · #{{ ev.id }} · {{ formatDateTime(ev.created_at) }}
                    </div>
                  </div>
                </div>
              </div>
            </div>

            <!-- 巡查员验收操作区 -->
            <div v-if="canAcceptTicket" class="acceptance-action-panel">
              <h4 class="sub-heading">巡查员现场验收结论</h4>

              <!-- 可选 1..10 张验收附图上传 -->
              <div class="upload-box">
                <label for="accept-photo-file-input" class="filter-label">可选上传验收照片（{{ uploadLimits.limits ? `最多 ${uploadLimits.limits.max_files} 张，单张不超过 ${formatFileSize(uploadLimits.limits.max_file_bytes)}` : '正在获取上传限制' }}）</label>
                <div style="display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 6px">
                  <input
                    id="accept-photo-file-input"
                    ref="acceptFileInputRef"
                    type="file"
                    multiple
                    accept="image/jpeg,image/png,image/webp"
                    :disabled="!uploadLimits.canUpload || ticketWriteBlocked || acceptPreparing"
                    @change="onAcceptanceFilesChange"
                  />
                  <a-button
                    v-if="pendingAcceptFiles.length > 0"
                    
                    
                    :disabled="acceptPhotoUploading || ticketWriteBlocked || acceptPreparing || !uploadLimits.canUpload"
                    @click="handleManualUploadAcceptPhotos"
                  >
                    {{ acceptPhotoUploading ? '上传中...' : `立即上传 (${pendingAcceptFiles.length} 张)` }}
                  </a-button>
                </div>
                <div v-if="uploadedAcceptEvidenceIds.length > 0" class="hint-text" style="margin-top: 4px">
                  本会话已上传待绑定验收照片 {{ uploadedAcceptEvidenceIds.length }} 张（页面刷新后暂存不保留；已上传文件在上方证据对照区查看，重新上传会新增附件）
                </div>
                <div v-if="acceptPhotoError" class="tomori-field-error">{{ acceptPhotoError }}</div>
                <ul v-if="pendingAcceptFiles.length > 0" class="pending-file-list">
                  <li v-for="(file, idx) in pendingAcceptFiles" :key="`${file.name}-${idx}`" class="pending-file-item">
                    <span>{{ file.name }}（{{ formatFileSize(file.size) }}）</span>
                    <a-button :disabled="acceptPreparing" style="padding: 2px 8px; font-size: 12px" @click="removePendingAcceptFile(idx)">
                      移除
                    </a-button>
                  </li>
                </ul>
              </div>

              <div class="accept-decision-buttons">
                <a-button
                  
                  data-testid="accept-pass-btn"
                  :disabled="acceptPreparing"
                  
                  :type="acceptDecision === 'APPROVED' ? 'primary' : 'secondary'" status="success" :aria-pressed="acceptDecision === 'APPROVED'"
                  @click="selectAcceptDecision('APPROVED')"
                >
                  验收通过（APPROVED）
                </a-button>
                <a-button
                  
                  data-testid="accept-reject-btn"
                  :disabled="acceptPreparing"
                  
                  :type="acceptDecision === 'REJECTED' ? 'primary' : 'secondary'" status="danger" :aria-pressed="acceptDecision === 'REJECTED'"
                  @click="selectAcceptDecision('REJECTED')"
                >
                  驳回返修（REJECTED）
                </a-button>
              </div>

              <a-alert
                v-if="acceptDecision === 'APPROVED'"
                type="warning"
                :closable="false"
                show-icon
                style="margin-top: 10px"
              >
                通过后工单将关闭，不可再次返修
              </a-alert>

              <label class="form-field" style="margin-top: 10px"><span class="filter-label">验收意见（驳回返修时必填）</span><a-textarea v-model="acceptComment" :disabled="acceptPreparing" :textarea-attrs="{ 'data-testid': 'accept-comment-input' }" placeholder="验收意见（驳回返修时必填）" /></label>

              <div class="form-actions-row">
                <a-button
                  
                  data-testid="accept-submit-btn"
                  type="primary"
                  :disabled="!canSubmitAcceptance"
                  @click="handleSubmitAcceptance"
                >
                  {{ acceptSubmit.isSubmitting.value ? '提交中...' : '提交验收结论' }}
                </a-button>
              </div>
            </div>

            <!-- 驳回后同事务生成的返修单即时回显（不依赖 canAcceptTicket，状态切换后仍可见） -->
            <a-alert
              v-if="lastReworkCreated"
              data-testid="acceptance-rework-created"
              :data-round-no="String(lastReworkCreated.round_no)"
              type="warning"
              :closable="false"
              show-icon
              style="margin-top: 12px"
            >
              <template #title>
                已生成第 {{ lastReworkCreated.round_no }} 轮返修单（{{ lastReworkCreated.rework_no }}）
              </template>
              <div v-if="lastReworkCreated.requires_manual_review">
                已超返修轮次阈值，工单已进入等待管理员复核态（MANUAL_REVIEW）
              </div>
              <div v-else>
                已自动生成返修单，工单将重新进入派工（REWORK_PENDING_DISPATCH）
              </div>
            </a-alert>
          </a-card>
        </div>
        <aside class="detail-sidebar">
          <div class="workspace-heading">
            <h2>工单管理</h2>
            <p>根据当前状态进行改派、复核或撤销。</p>
          </div>
          <!-- 管理员异常升级与人工复核裁决 -->
          <a-card v-if="authStore.roleCode === 'ADMIN'">
            <h3 class="section-heading">管理员改派与人工复核</h3>

            <div class="escalation-toolbar">
              <a-button
                
                data-testid="escalation-reassign-btn"
                status="warning"
                :disabled="!canReassignTicket"
                @click="openReassignDialog"
              >
                改派 / 超时升级改派
              </a-button>
              <a-button
                
                data-testid="escalation-manual-review-btn"
                
                :disabled="!canReviewResolve"
                @click="focusResolveSection"
              >
                进入人工复核裁决
              </a-button>
            </div>

            <div class="review-resolve-panel">
              <div class="filter-label" style="margin-bottom: 8px">
                复核裁决选项（仅 MANUAL_REVIEW 状态可提交，不提供默认选中，须显式选择）
              </div>
              <a-radio-group :model-value="resolveResolution ?? ''" class="radio-group-vertical" direction="vertical" name="review-resolution" :disabled="!canReviewResolve || resolvePreparing" @change="(value) => { resolveResolution = value ? value as ReviewResolution : null }">
                <a-radio v-for="opt in resolutionOptions" :key="opt.value" :value="opt.value">{{ opt.label }}</a-radio>
              </a-radio-group>

              <div class="form-field" style="margin-top: 10px">
                <label><span class="filter-label">复核裁决理由（必填；选择 SPECIAL_CLOSE 时至少 10 个字）</span><a-textarea ref="resolveReasonInputRef" v-model="resolveReason" :textarea-attrs="{ 'data-testid': 'escalation-resolve-reason-input' }" :disabled="!canReviewResolve || resolvePreparing" placeholder="请填写人工复核裁决理由" /></label>
                <div
                  v-if="resolveResolution === 'SPECIAL_CLOSE' && resolveReason.trim().length > 0 && resolveReason.trim().length < 10"
                  class="tomori-field-error"
                >
                  特批关闭结案（SPECIAL_CLOSE）理由不得少于 10 个字（当前 {{ resolveReason.trim().length }} 字）
                </div>
              </div>

              <div v-if="isSpecialClose" class="urge-fields-block">
                <label class="form-field"><span class="filter-label">督促时间（必填；本地时间，提交时转为 UTC）</span><a-input v-model="resolveUrgedAt" :input-attrs="{ type: 'datetime-local', 'data-testid': 'escalation-urged-at-input' }" :disabled="!canReviewResolve || resolvePreparing" /></label>

                <label class="form-field"><span class="filter-label">受督促单位（必填，不超过 128 字）</span><a-input v-model="resolveUrgedUnit" :input-attrs="{ maxlength: 128, 'data-testid': 'escalation-urged-unit-input' }" :disabled="!canReviewResolve || resolvePreparing" placeholder="填写受督促单位名称" /></label>

                <div class="form-field">
                  <label for="urge-evidence-file-input" class="filter-label">督促凭证附件（必填，{{ uploadLimits.limits ? `最多 ${uploadLimits.limits.max_files} 张，单张不超过 ${formatFileSize(uploadLimits.limits.max_file_bytes)}` : '正在获取上传限制' }}）</label>
                  <input
                    id="urge-evidence-file-input"
                    ref="urgeFileInputRef"
                    type="file"
                    multiple
                    accept="image/jpeg,image/png,image/webp"
                    data-testid="escalation-urge-evidence-input"
                    :disabled="!canReviewResolve || resolvePreparing || urgeEvidenceUploading || !uploadLimits.canUpload"
                    @change="onUrgeFilesChange"
                  />
                  <ul v-if="pendingUrgeFiles.length > 0" class="pending-file-list">
                    <li
                      v-for="(file, idx) in pendingUrgeFiles"
                      :key="`urge-${file.name}-${idx}`"
                      class="pending-file-item"
                    >
                      <span>{{ file.name }}（{{ formatFileSize(file.size) }}）</span>
                      <a-button
                        
                        
                        style="padding: 2px 8px; font-size: 12px"
                        :disabled="resolvePreparing" @click="removePendingUrgeFile(idx)"
                      >
                        移除
                      </a-button>
                    </li>
                  </ul>
                  <div v-if="uploadedUrgeEvidenceIds.length > 0" class="hint-text" style="margin-top: 4px">
                    本会话已上传督促凭证 {{ uploadedUrgeEvidenceIds.length }} 份（页面刷新后暂存不保留；已上传文件在下方证据对照区查看，重新上传会新增附件）
                  </div>
                  <div v-if="urgeEvidenceError" class="tomori-field-error">{{ urgeEvidenceError }}</div>
                  <div
                    v-else-if="uploadedUrgeEvidenceIds.length + pendingUrgeFiles.length === 0"
                    class="hint-text"
                  >
                    未提供督促凭证时不可提交特批关闭；若页面曾刷新，本会话暂存不会保留，历史附件可在详情证据区查看，需要重新选择文件上传（会新增附件）
                  </div>
                </div>
              </div>

              <div class="form-actions-row">
                <a-button
                  
                  data-testid="escalation-resolve-btn"
                  type="primary"
                  :disabled="!canSubmitResolve"
                  @click="handleReviewResolve"
                >
                  {{ resolveSubmit.isSubmitting.value ? '裁决中...' : '提交人工复核裁决' }}
                </a-button>
              </div>
            </div>
          </a-card>

          <!-- 派工前撤销误报（保持 DOM 可见 + disabled，符合 §8.5 / R6） -->
          <a-card>
            <div style="display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap">
              <h3 class="section-heading" style="margin: 0">派工前撤销误报</h3>
              <a-button
                
                data-testid="workorder-cancel-btn"
                status="danger"
                :disabled="!canCancelTicket"
                @click="focusCancelReason"
              >
                撤销误报
              </a-button>
            </div>
            <div class="cell-sub" style="margin-top: 6px">
              仅 AI_CANDIDATE_PENDING / PENDING_DISPATCH 状态允许撤销；巡查员可撤销本人报障，或撤销本区域已获有效巡查授权的 AI 草稿。返修待派工需由管理员走人工复核裁决。
            </div>
            <label class="form-field" style="margin-top: 10px"><span class="filter-label">撤销误报原因（必填）</span><a-textarea ref="cancelReasonInputRef" v-model="cancelReason" :textarea-attrs="{ 'data-testid': 'workorder-cancel-reason-input' }" :disabled="!canCancelTicket" placeholder="请填写撤销误报原因（必填）" /></label>
            <div class="form-actions-row">
              <a-button
                
                data-testid="workorder-cancel-confirm-btn"
                status="danger"
                :disabled="!canCancelTicket || cancelReason.trim().length === 0 || cancelSubmit.isSubmitting.value"
                @click="handleCancelConfirm"
              >
                {{ cancelSubmit.isSubmitting.value ? '撤销中...' : '确认撤销' }}
              </a-button>
            </div>
          </a-card>
        </aside>
      </div>

      <div class="history-heading">
        <h2>处置历史</h2>
        <p>追溯返修、维修过程、派工验收与操作记录。</p>
      </div>
      <div class="detail-history-layout">
        <!-- 返修历史 -->
        <a-card>
          <h3 class="section-heading">返修历史（{{ ticket.rework_orders.length }}）</h3>
          <div data-testid="rework-history-list" class="rework-history-list">
            <div v-if="ticket.rework_orders.length === 0" class="evidence-empty">
              暂无返修记录
            </div>
            <div
              v-for="(rw, idx) in ticket.rework_orders"
              :key="rw.id"
              :data-testid="`rework-item-${idx}`"
              class="rework-item-card"
            >
              <div class="rework-item-head">
                <strong class="cell-mono">{{ rw.rework_no }}</strong>
                <span>第 {{ rw.round_no }} 轮</span>
                <StatusTag :status="rw.status" kind="rework" />
                <a-tag v-if="rw.requires_manual_review" color="red" size="small">超阈值强制复核</a-tag>
              </div>
              <div class="rework-item-reason">驳回原因：{{ rw.reject_reason }}</div>
              <div v-if="rw.manual_review_decision" class="cell-sub" style="margin-top: 4px">
                复核结论：{{ rw.manual_review_decision }}
                <span v-if="rw.manual_review_note"> · {{ rw.manual_review_note }}</span>
                <span v-if="rw.manual_review_decided_at">（{{ formatDateTime(rw.manual_review_decided_at) }}）</span>
              </div>
            </div>
          </div>
        </a-card>

        <!-- 维修过程与安全检查记录汇总 -->
        <a-card>
          <h3 class="section-heading">维修过程与耗材记录（{{ ticket.repair_processes.length }}）</h3>
          <div v-if="ticket.repair_processes.length === 0" class="evidence-empty">
            暂无维修完工记录
          </div>
          <div v-else class="process-list">
            <div v-for="proc in ticket.repair_processes" :key="proc.id" class="process-card">
              <div class="process-header">
                <strong>维修记录 #{{ proc.id }}</strong>
                <a-tag :color="proc.electrical_safety_checked ? 'green' : 'red'" size="small">{{ proc.electrical_safety_checked ? '电气安全六件套已确认' : '未完成安全检查' }}</a-tag>
                <span class="cell-sub">到场：{{ formatDateTime(proc.arrived_at) }}</span>
              </div>
              <div class="safety-flags-row">
                <a-tag v-for="item in SAFETY_CHECKLIST_ITEMS" :key="item.key" :color="proc.safety_checklist_json?.[item.key] ? 'green' : 'gray'" size="small">{{ item.label }}</a-tag>
              </div>
              <div class="process-field"><strong>安全说明：</strong>{{ proc.safety_note }}</div>
              <div v-if="proc.root_cause" class="process-field"><strong>故障根因：</strong>{{ proc.root_cause }}</div>
              <div class="process-field"><strong>维修过程：</strong>{{ proc.repair_summary }}</div>
              <div v-if="proc.materials && proc.materials.length > 0" class="process-field">
                <strong>使用耗材：</strong>
                <span>
                  {{
                    proc.materials
                      .map((m) => `${m.material_name} (${m.material_code}) × ${m.quantity} ${m.unit}`)
                      .join('；')
                  }}
                </span>
              </div>
            </div>
          </div>
        </a-card>

        <!-- 派工记录与验收记录 -->
        <a-card>
          <h3 class="section-heading">派工与验收历史</h3>
          <div class="two-col-history">
            <div>
              <h4 class="sub-heading">派工记录（{{ ticket.dispatches.length }}）</h4>
              <div v-if="ticket.dispatches.length === 0" class="evidence-empty">暂无派工记录</div>
              <div v-for="d in ticket.dispatches" :key="d.id" class="history-item">
                <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px">
                  <span>
                    派工 #{{ d.id }} · {{ d.technician_full_name || d.technician_username || `维修员#${d.technician_account_id}` }}
                  </span>
                  <StatusTag :status="d.status" kind="dispatch" />
                </div>
                <div class="cell-sub">
                  派单：{{ formatDateTime(d.dispatched_at) }} · 接单截止：{{ formatDateTime(d.accept_deadline_at) }}
                </div>
                <div v-if="d.reject_reason" class="cell-sub" style="color: var(--tomori-danger)">
                  拒单原因：{{ d.reject_reason }}
                </div>
                <div v-if="d.escalate_reason" class="cell-sub" style="color: var(--tomori-warning)">
                  升级原因：{{ d.escalate_reason }}
                </div>
              </div>
            </div>

            <div>
              <h4 class="sub-heading">验收记录（{{ ticket.acceptances.length }}）</h4>
              <div v-if="ticket.acceptances.length === 0" class="evidence-empty">暂无验收记录</div>
              <div v-for="acc in ticket.acceptances" :key="acc.id" class="history-item">
                <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px">
                  <span>验收 #{{ acc.id }}</span>
                  <a-tag :color="acc.decision === 'APPROVED' ? 'green' : 'red'" size="small">{{ acc.decision === 'APPROVED' ? '验收通过 (APPROVED)' : '驳回返修 (REJECTED)' }}</a-tag>
                </div>
                <div class="cell-sub">时间：{{ formatDateTime(acc.accepted_at) }}</div>
                <div v-if="acc.comment" class="cell-sub">意见：{{ acc.comment }}</div>
              </div>
            </div>
          </div>
        </a-card>

        <!-- 操作审计时间线 -->
        <a-card>
          <h3 class="section-heading">操作审计时间线（{{ ticket.timeline.length }}）</h3>
          <div v-if="ticket.timeline.length === 0" class="evidence-empty">暂无审计记录</div>
          <div v-else class="timeline-list">
            <div v-for="entry in ticket.timeline" :key="entry.id" class="timeline-row">
              <div class="timeline-dot" />
              <div class="timeline-body">
                <div class="timeline-head">
                  <strong>{{ entry.action }}</strong>
                  <span class="cell-sub">
                    {{ entry.actor_username || 'SYSTEM' }}
                    <span v-if="entry.actor_role_code">
                      （{{ ROLE_LABELS[entry.actor_role_code] }}）
                    </span>
                  </span>
                  <span class="cell-sub">{{ formatDateTime(entry.created_at) }}</span>
                </div>
              </div>
            </div>
          </div>
        </a-card>
      </div>

      <!-- 手工调级弹窗 (:teleported="false") -->
      <AccessibleModal v-model:visible="regradeDialogVisible" title="手工调整工单优先级" width="440px" :render-to-body="false" :mask-closable="!regradeSubmit.isSubmitting.value" :esc-to-close="!regradeSubmit.isSubmitting.value" :closable="!regradeSubmit.isSubmitting.value" @error="handleModalError">
        <template #default="{ popupContainer }">
          <TicketOperationRecovery v-if="regradeDialogVisible" :key="ticketId" :ticket-id="ticketId" />
          <a-alert v-if="ticketIntent?.kind === 'regrade' && ticketIntent.phase === 'unknown'" type="warning" :closable="false">
            调级结果未知。你也可以核对原始内容后原样重试。
            <div><div v-for="(line, index) in intentSummary" :key="index">{{ line }}</div></div>
            <a-button :disabled="!canRetryTicketIntent" @click="retryTicketIntent">原样重试</a-button>
          </a-alert>
          <a-alert type="info" :closable="false" show-icon style="margin-bottom: 12px">
            郑州市令第 152 号规定 48 小时修复基线；本单以已记录的维修截止时间为准，调整优先级不会重置或顺延。
          </a-alert>
          <label class="form-field"><span class="filter-label">目标优先级</span><a-select v-model="regradePriority" :popup-container="popupContainer" :disabled="!canRegradeTicket"><a-option v-for="opt in priorityOptions" :key="opt.value" :value="opt.value">{{ opt.label }}</a-option></a-select></label>
          <label class="form-field" style="margin-top: 12px"><span class="filter-label">调级原因（必填）</span><a-textarea v-model="regradeReason" :disabled="!canRegradeTicket" placeholder="请填写优先级调整理由" /></label>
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
            <a-button :disabled="!canRetryTicketIntent" @click="retryTicketIntent">原样重试</a-button>
            <a-button :disabled="ticketsStore.loadingDetail || recoveryChecking" @click="loadDetail">刷新核对</a-button>
          </a-alert>
          <div v-if="loadingCandidates" class="evidence-empty">正在查询本区域合规维修员...</div>
          <template v-else>
            <label class="form-field"><span class="filter-label">选择维修员</span>
              <a-select :model-value="dispatchCandidateId ?? ''" :popup-container="popupContainer" :disabled="!canDispatchTicket" placeholder="请选择接单维修员" @change="(value) => { dispatchCandidateId = typeof value === 'number' ? value : null }">
                <a-option v-for="c in candidateList" :key="c.account_id" :value="c.account_id">{{ c.full_name }} ({{ c.username }}) · 在途 {{ c.active_dispatch_count }}/{{ c.max_active_dispatch }} · 得分 {{ c.recommend_score.toFixed(2) }}</a-option>
                <a-option v-for="ex in excludedList" :key="`ex-${ex.account_id}`" :value="ex.account_id" disabled>{{ ex.full_name }} ({{ ex.username }}) · {{ getNotEligibleReasonText(ex.reason) }}</a-option>
              </a-select>
            </label>
            <label class="form-field" style="margin-top: 12px"><span class="filter-label">派工备注（可选）</span><a-textarea v-model="dispatchRemark" :disabled="!canDispatchTicket" placeholder="可填写现场注意事项" /></label>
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
            <a-button :disabled="!canRetryTicketIntent" @click="retryTicketIntent">原样重试</a-button>
            <a-button :disabled="ticketsStore.loadingDetail || recoveryChecking" @click="loadDetail">刷新核对</a-button>
          </a-alert>
          <div v-if="loadingCandidates" class="evidence-empty">正在查询本区域合规维修员...</div>
          <template v-else>
            <label class="form-field"><span class="filter-label">选择新接单维修员</span>
              <a-select :model-value="reassignCandidateId ?? ''" :popup-container="popupContainer" :disabled="!canReassignTicket" placeholder="请选择接单维修员" @change="(value) => { reassignCandidateId = typeof value === 'number' ? value : null }">
                <a-option v-for="c in candidateList" :key="c.account_id" :value="c.account_id">{{ c.full_name }} ({{ c.username }}) · 在途 {{ c.active_dispatch_count }}/{{ c.max_active_dispatch }}</a-option>
                <a-option v-for="ex in excludedList" :key="`ex-${ex.account_id}`" :value="ex.account_id" disabled>{{ ex.full_name }} ({{ ex.username }}) · {{ getNotEligibleReasonText(ex.reason) }}</a-option>
              </a-select>
            </label>
            <a-checkbox v-model="reassignEscalate" :disabled="!canReassignTicket" style="margin-top: 12px">标记为超时/异常升级改派（旧派工置为 ESCALATED）</a-checkbox>
            <label class="form-field" style="margin-top: 12px"><span class="filter-label">改派原因（必填）</span><a-textarea v-model="reassignReason" :disabled="!canReassignTicket" placeholder="请填写改派或超时升级改派原因" /></label>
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
    <AccessibleModal v-model:visible="draftUnavailableVisible" title="无法恢复草稿" :render-to-body="false" @error="handleModalError">
      此草稿缺少完整候选数据，无法继续确认。请重新分析或人工报障；原草稿仍然存在。
      <template #footer><a-button type="primary" @click="draftUnavailableVisible = false">确定</a-button></template>
    </AccessibleModal>
  </div>
</template>

<style scoped>
.ticket-detail-page {
  display: flex;
  flex-direction: column;
  gap: 24px;
  min-width: 0;
  overflow-wrap: anywhere;
}

.ticket-detail-page .tomori-page-header { margin-bottom: 0; }
.ticket-detail-page :deep(.arco-card) { min-width: 0; }

.page-heading-group,
.detail-top-bar,
.detail-no-group,
.detail-actions-inline,
.form-actions-row,
.accept-decision-buttons,
.escalation-toolbar,
.rework-item-head,
.process-header,
.safety-flags-row,
.timeline-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  min-width: 0;
}

.page-heading-group { gap: 16px; }
.ticket-detail-page .tomori-page-title { font-size: 20px; font-weight: 500; }
.detail-top-bar { justify-content: space-between; gap: 16px; margin-bottom: 16px; }
.detail-ticket-no { font-size: 16px; font-weight: 500; font-variant-numeric: tabular-nums; }
.detail-title { margin: 0 0 8px; font-size: 20px; line-height: 1.4; font-weight: 500; }
.detail-desc { max-width: 80ch; margin: 0 0 24px; color: var(--tomori-text-secondary); line-height: 1.7; }

.detail-summary-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(240px, 0.45fr);
  gap: 24px;
  padding-top: 24px;
  border-top: 1px solid var(--tomori-border);
}

.detail-location-grid,
.detail-meta-grid,
.form-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 210px), 1fr));
  gap: 16px 24px;
  min-width: 0;
}

.detail-meta-grid { margin-top: 24px; }
.meta-cell,
.form-field { display: flex; flex-direction: column; gap: 8px; min-width: 0; }
.meta-label,
.filter-label { color: var(--tomori-text-secondary); font-size: 14px; line-height: 1.5; }
.meta-value { color: var(--tomori-text); font-size: 14px; }
.location-cell .meta-value { font-size: 16px; font-weight: 500; }
.detail-deadlines { display: grid; align-content: start; gap: 24px; padding: 16px; background: var(--tomori-surface-muted); border-left: 2px solid var(--tomori-border); }
.is-overdue-text { color: var(--tomori-danger); font-weight: 500; }

.status-note-box,
.manual-review-banner { margin-top: 16px; padding: 12px 16px; border-radius: 4px; font-size: 14px; }
.status-note-box { background: var(--tomori-surface-muted); color: var(--tomori-text-secondary); }
.manual-review-banner { border: 1px solid #fdcdc5; background: #ffece8; color: var(--tomori-danger); }

.detail-workspace {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 336px;
  align-items: start;
  gap: 24px;
}

.detail-main,
.detail-sidebar { display: flex; flex-direction: column; gap: 16px; min-width: 0; }
.workspace-heading h2,
.history-heading h2 { margin: 0; font-size: 16px; line-height: 1.5; font-weight: 500; }
.workspace-heading p,
.history-heading p { margin: 4px 0 0; color: var(--tomori-text-muted); font-size: 14px; }
.section-heading { margin: 0 0 16px; font-size: 16px; line-height: 1.5; font-weight: 500; }
.sub-heading { margin: 0 0 12px; font-size: 14px; line-height: 1.5; font-weight: 500; }

.draft-evidences-grid,
.evidence-compare-grid,
.two-col-history {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 260px), 1fr));
  gap: 24px;
  min-width: 0;
}

.draft-evidence-card { min-width: 0; }
.baseline-note { margin-top: 8px; padding: 8px 12px; border-radius: 4px; background: #fff7e8; color: var(--tomori-warning); font-size: 12px; }
.draft-ai-summary { display: flex; flex-direction: column; gap: 8px; margin-top: 8px; }
.draft-cand-row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 14px; }
.form-actions-row { margin-top: 16px; }
.evidence-column { min-width: 0; padding: 0; }
.evidence-col-title { margin-bottom: 16px; padding-bottom: 12px; border-bottom: 1px solid var(--tomori-border); font-size: 14px; font-weight: 500; }
.evidence-thumb-list { display: flex; flex-direction: column; gap: 16px; }
.evidence-thumb-card { min-width: 0; }
.evidence-empty { padding: 24px 16px; background: var(--tomori-surface-muted); border-radius: 4px; text-align: center; color: var(--tomori-text-muted); font-size: 14px; }
.acceptance-action-panel { margin-top: 24px; padding-top: 24px; border-top: 1px solid var(--tomori-border); }

.upload-box,
.urge-fields-block { margin-bottom: 16px; padding: 16px; border: 1px dashed #c9cdd4; border-radius: 4px; background: var(--tomori-surface-muted); }
.upload-box:focus-within,
.urge-fields-block:focus-within { border-color: var(--tomori-primary); }
.urge-fields-block { display: flex; flex-direction: column; gap: 16px; margin-top: 16px; }
.pending-file-list { display: flex; flex-direction: column; gap: 8px; list-style: none; padding: 0; margin: 12px 0 0; }
.pending-file-item { display: flex; justify-content: space-between; align-items: center; gap: 16px; min-width: 0; font-size: 14px; }
.pending-file-item > span { min-width: 0; flex: 1; }
.pending-file-item > button { flex-shrink: 0; }
.hint-text { color: var(--tomori-text-secondary); font-size: 12px; line-height: 1.6; }

.escalation-toolbar { margin-bottom: 16px; }
.review-resolve-panel { padding-top: 16px; border-top: 1px solid var(--tomori-border); }
.radio-group-vertical { display: flex; flex-direction: column; gap: 8px; }
.radio-group-vertical :deep(.arco-radio) { min-height: 40px; align-items: center; padding: 8px 0; }

.detail-history-layout { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); align-items: start; gap: 24px; }
.detail-history-layout > .arco-card:nth-child(n + 3) { grid-column: 1 / -1; }
.rework-history-list,
.process-list { display: flex; flex-direction: column; gap: 0; }
.rework-item-card,
.process-card,
.history-item { min-width: 0; padding: 16px 0; border-bottom: 1px solid var(--tomori-border); font-size: 14px; }
.rework-item-card:first-child,
.process-card:first-child,
.history-item:first-of-type { padding-top: 0; }
.rework-item-card:last-child,
.process-card:last-child,
.history-item:last-child { padding-bottom: 0; border-bottom: 0; }
.rework-item-head,
.process-header { margin-bottom: 8px; }
.rework-item-reason { color: var(--tomori-text-secondary); }
.safety-flags-row { margin-bottom: 12px; }
.process-field { margin-top: 8px; font-size: 14px; line-height: 1.7; }

.timeline-list { display: flex; flex-direction: column; gap: 0; }
.timeline-row { position: relative; display: flex; align-items: flex-start; gap: 16px; min-width: 0; padding-bottom: 24px; }
.timeline-row::before { position: absolute; top: 12px; bottom: 0; left: 3px; width: 1px; background: var(--tomori-border); content: ''; }
.timeline-row:last-child { padding-bottom: 0; }
.timeline-row:last-child::before { display: none; }
.timeline-dot { position: relative; width: 8px; height: 8px; border: 2px solid var(--tomori-primary); border-radius: 50%; background: var(--tomori-surface); margin-top: 6px; flex-shrink: 0; }
.timeline-body { min-width: 0; }
.timeline-head { gap: 8px 16px; font-size: 14px; }
.cell-mono { font-variant-numeric: tabular-nums; }
.cell-sub { font-size: 12px; color: var(--tomori-text-muted); line-height: 1.6; }
.ticket-detail-page strong { font-weight: 500; }

.ticket-detail-page :deep(.arco-btn) { min-height: 40px; white-space: normal; line-height: 1.5; }
.ticket-detail-page :deep(.arco-input-wrapper),
.ticket-detail-page :deep(.arco-select-view) { min-height: 40px; }
.ticket-detail-page input[type='file'] { width: 100%; max-width: 100%; min-height: 40px; font: inherit; color: var(--tomori-text-secondary); }
.ticket-detail-page input[type='file']::file-selector-button { min-height: 40px; margin-right: 12px; padding: 8px 12px; border: 1px solid #c9cdd4; border-radius: 4px; background: var(--tomori-surface); color: var(--tomori-text); font: inherit; cursor: pointer; }
.ticket-detail-page :deep(.arco-alert) { min-width: 0; }
.ticket-detail-page :deep(.arco-alert-title),
.ticket-detail-page :deep(.arco-alert-content) { font-size: 14px; line-height: 1.6; }
.state-box { padding: 32px 24px; text-align: center; color: var(--tomori-text-secondary); }

@media (max-width: 1199px) {
  .detail-workspace { grid-template-columns: minmax(0, 1fr); }
  .detail-sidebar { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 320px), 1fr)); align-items: start; }
  .detail-sidebar > .workspace-heading { grid-column: 1 / -1; }
}

@media (max-width: 767px) {
  .ticket-detail-page { gap: 16px; }
  .ticket-detail-page :deep(.arco-card-body) { padding: 16px; }
  .ticket-detail-page .tomori-page-header { align-items: flex-start; }
  .page-heading-group { align-items: flex-start; gap: 8px; }
  .detail-summary-layout,
  .detail-history-layout { grid-template-columns: minmax(0, 1fr); gap: 16px; }
  .detail-summary-layout { padding-top: 16px; }
  .detail-deadlines { gap: 16px; }
  .detail-meta-grid { margin-top: 16px; }
  .detail-history-layout > .arco-card:nth-child(n + 3) { grid-column: auto; }
  .detail-workspace { gap: 24px; }
  .evidence-compare-grid,
  .two-col-history { gap: 24px; }
  .detail-actions-inline { width: 100%; }
  .detail-actions-inline > button,
  .form-actions-row > button,
  .accept-decision-buttons > button { flex: 1 1 auto; }
  .detail-sidebar .escalation-toolbar > button { width: 100%; }
  .ticket-detail-page :deep(.arco-btn),
  .ticket-detail-page :deep(.arco-input-wrapper),
  .ticket-detail-page :deep(.arco-select-view),
  .ticket-detail-page input[type='file'],
  .ticket-detail-page input[type='file']::file-selector-button,
  .radio-group-vertical :deep(.arco-radio) { min-height: 44px; }
}
</style>
