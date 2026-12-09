<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { onBeforeRouteLeave, useRouter } from 'vue-router'
import { Message } from '@arco-design/web-vue'
import TicketOperationRecovery from '@/components/TicketOperationRecovery.vue'
import { confirmAction } from '@/shared/confirm'
import { useTicketActions } from '@/features/tickets/actions'
import { patchTicketApi } from '@/api/tickets'
import type { TicketOperationKind } from '@/api/ticketOperation'
import { isApiError } from '@/shared/api'
import {
  CANDIDATE_DECISION_LABELS,
  FAULT_TYPE_LABELS,
  MANUAL_NOTE_REQUIRED_FAULT_TYPES,
  PRIORITY_META,
} from '@/shared/enums'
import { formatFileSize } from '@/shared/format'
import { useIdempotentSubmit } from '@/shared/idempotency'
import type {
  FaultType,
  FaultTicketOut,
  LightingPointOut,
} from '@/shared/types'
import { MAX_UPLOAD_FILES, MAX_UPLOAD_SIZE_BYTES, validateStaticImageFiles } from '@/shared/upload'
import { useUploadLimitsStore } from '@/shared/uploadLimits'
import { useAuthStore } from '@/stores/auth'
import { useInspectionStore } from '@/stores/inspection'
import { useMetadataStore } from '@/stores/metadata'
import { useTicketsStore } from '@/stores/tickets'
import InspectionCandidateViewer from './components/InspectionCandidateViewer.vue'
import {
  FAULT_TYPE_OPTIONS,
  SCENE_LIGHTING_OPTIONS,
} from './inspectionHelpers'

const router = useRouter()
const authStore = useAuthStore()
const allowsTicketAction = useTicketActions(authStore)
const store = useInspectionStore()
const ticketsStore = useTicketsStore()
const confirmIntent = computed(() => {
  const ticketId = store.draftTicket?.id
  const intent = ticketId == null ? undefined : ticketsStore.ticketIntents[ticketId]
  return intent?.kind === 'confirm' && intent.sessionGeneration === authStore.sessionGeneration ? intent : null
})
const confirmIntentSummary = computed<string[]>(() => {
  const payload = confirmIntent.value?.payload
  if (!payload) return []
  const empty = (value: string | null | undefined) => value || '未填写'
  const lines = [
    `故障类型：${FAULT_TYPE_LABELS[payload.fault_type]}；优先级覆盖：${payload.priority_override ? PRIORITY_META[payload.priority_override].label : '未覆盖'}；安全标记：${payload.safety_flag ? '是' : '否'}`,
    `标题：${empty(payload.title)}；描述：${empty(payload.description)}；人工说明：${empty(payload.manual_note)}`,
  ]
  for (const item of payload.candidate_decisions) {
    lines.push(`证据 ID：${item.evidence_id}；候选 ID：${item.candidate_id}；处置：${CANDIDATE_DECISION_LABELS[item.decision]}；故障类型：${item.fault_type ? FAULT_TYPE_LABELS[item.fault_type] : '未改判'}；人工说明：${empty(item.manual_note)}`)
  }
  return lines
})
const pendingConfirmIds = computed(() => Object.values(ticketsStore.recoverableOperations)
  .filter((operation) => operation.kind === 'confirm' && operation.owner === String(authStore.account?.id))
  .map((operation) => Number(operation.ticket)))
type RecoveryNotice = (typeof ticketsStore.operationNotices)[number]
const seenConfirmIds = ref<number[]>([])
watch(() => authStore.sessionGeneration, () => { seenConfirmIds.value = [] }, { flush: 'sync' })
watch(pendingConfirmIds, (ids) => {
  seenConfirmIds.value = [...new Set([...seenConfirmIds.value, ...ids])]
}, { immediate: true, flush: 'sync' })
const recoveryTicketIds = computed(() => {
  const ids = new Set([...pendingConfirmIds.value, ...seenConfirmIds.value])
  const draftId = store.draftTicket?.id
  if (draftId != null && (ticketsStore.recoverableOperations[draftId] || ticketsStore.operationNotices[draftId])) ids.add(draftId)
  return [...ids].filter((id) => {
    const pending = ticketsStore.recoverableOperations[id]
    return pending ? id === draftId || pending.kind === 'confirm' : Boolean(ticketsStore.operationNotices[id])
  })
})
const draftLocked = computed(() => {
  const id = store.draftTicket?.id
  return id != null && Boolean(ticketsStore.ticketIntents[id] || ticketsStore.recoverableOperations[id] ||
    ticketsStore.staleTicketIds.includes(id) || ticketsStore.writingTicketIds.includes(id) ||
    ticketsStore.checkingOperationIds.includes(id))
})
const analysisRecoveryLocked = computed(() => Boolean(store.pendingAnalysis) || store.analysisRecoveryAfterRefresh)
const draftActionsLocked = computed(() => draftLocked.value || ticketsStore.operationStorageError || analysisRecoveryLocked.value)
const staleDraftId = computed(() => {
  const id = store.draftTicket?.id
  return id != null && ticketsStore.staleTicketIds.includes(id) ? id : null
})
const metadataStore = useMetadataStore()
const uploadLimits = useUploadLimitsStore()
const effectiveLimits = computed(() => uploadLimits.limits && ({
  maxFiles: Math.min(MAX_UPLOAD_FILES, uploadLimits.limits.max_files),
  maxBytes: Math.min(MAX_UPLOAD_SIZE_BYTES, uploadLimits.limits.max_file_bytes),
}))

const analyzeSubmit = shallowRef(useIdempotentSubmit())

const fileInputRef = ref<HTMLInputElement | null>(null)
const candidateViewerRef = ref<InstanceType<typeof InspectionCandidateViewer> | null>(null)
const submitting = ref(false)
const submittedSuccess = ref(false)
const assetSyncInProgress = ref(false)
const validatingFiles = ref(0)
let assetRequest = 0
let fileRequest = 0
let pointRequest = 0
const contextRevision = ref(0)
let pointRevision = 0
let viewActive = true
const previousPointId = ref<number | null>(store.lightingPointId)

function captureContext() {
  const session = authStore.sessionGeneration
  return () => viewActive && session === authStore.sessionGeneration
}

onBeforeUnmount(() => {
  viewActive = false
  assetRequest++
  fileRequest++
  pointRequest++
})

watch(() => authStore.sessionGeneration, () => {
  assetRequest++
  fileRequest++
  pointRequest++
  contextRevision.value++
  pointRevision++
  previousPointId.value = store.lightingPointId
  submitting.value = false
  submittedSuccess.value = false
  assetSyncInProgress.value = false
  if (fileInputRef.value) fileInputRef.value.value = ''
  analyzeSubmit.value = useIdempotentSubmit()
  const isCurrent = captureContext()
  void nextTick().then(() => {
    if (isCurrent() && authStore.isAuthenticated) void loadUploadLimits()
  })
}, { flush: 'sync' })

async function loadUploadLimits(): Promise<void> {
  try {
    await uploadLimits.load()
  } catch {
    // The shared store exposes the current session's error state to the view.
  }
}

watch(() => uploadLimits.status, () => { fileRequest++ }, { flush: 'sync' })

watch(() => store.lightingPointId, (pointId) => {
  previousPointId.value = pointId
  pointRevision++
  fileRequest++
  submitting.value = false
  submittedSuccess.value = false
}, { flush: 'sync' })
watch(() => [
  store.lightingPointId, store.facilityAssetId, store.faultType, store.title,
  store.description, store.manualNote, store.safetyFlag, store.manualMode,
  store.files, store.evidences, store.draftTicket, store.selectedMainFaultType,
  JSON.stringify(store.decisions),
], () => { contextRevision.value++ }, { flush: 'sync' })

const authorizedInspectRegionIds = computed<Set<number>>(() => {
  const scopes = authStore.scopeAuthorizations.filter(
    (s) => s.is_active && s.scope_type === 'INSPECT',
  )
  return new Set(scopes.map((s) => s.region_id))
})

const visiblePoints = computed<LightingPointOut[]>(() => {
  const pts = metadataStore.points
  if (authStore.roleCode === 'ADMIN' || authorizedInspectRegionIds.value.size === 0) {
    return pts
  }
  return pts.filter((p) => authorizedInspectRegionIds.value.has(p.region_id))
})

const selectedPoint = computed<LightingPointOut | null>(
  () => metadataStore.points.find((p) => p.id === store.lightingPointId) ?? null,
)

const pointAssets = computed(() => {
  if (!store.lightingPointId) return []
  return metadataStore.assets.filter((a) => a.lighting_point_id === store.lightingPointId)
})

const qualityFailSummary = computed<string | null>(() => {
  const messages: string[] = []
  store.evidences.forEach((ev, idx) => {
    const res = ev.ai_result_json ?? ev
    const quality = res.image_quality
    if (quality?.quality_grade === 'fail') {
      const warnText = quality.warnings?.length ? quality.warnings.join('；') : '画面过暗、过曝或模糊'
      messages.push(`第 ${idx + 1} 张质量不合格 · ${warnText}`)
    }
  })
  return messages.length > 0 ? `${messages.join('；')}，请删除或重新拍摄合格图片后再确认` : null
})

const activePhotoError = computed<{ code: string; message: string } | null>(() => {
  if (store.photoError) return store.photoError
  if (qualityFailSummary.value) {
    return { code: 'IMAGE_QUALITY_FAIL', message: qualityFailSummary.value }
  }
  return null
})

const activeFaultType = computed<FaultType>(() =>
  store.manualMode ? store.faultType : store.selectedMainFaultType ?? 'OTHER',
)

const requiresManualNote = computed<boolean>(() =>
  MANUAL_NOTE_REQUIRED_FAULT_TYPES.includes(activeFaultType.value),
)

const canAnalyze = computed<boolean>(
  () =>
    !draftActionsLocked.value &&
    !store.draftTicket &&
    Boolean(store.lightingPointId) &&
    store.files.length >= 1 &&
    uploadLimits.canUpload &&
    Boolean(effectiveLimits.value && store.files.length <= effectiveLimits.value.maxFiles && store.files.every(file => file.size <= effectiveLimits.value!.maxBytes)) &&
    !store.photoError &&
    !store.manualSubmissionPending &&
    !validatingFiles.value &&
    !store.analyzeInProgress &&
    !analyzeSubmit.value.isSubmitting.value,
)

const canSubmit = computed<boolean>(() => {
  if (draftActionsLocked.value || submitting.value || store.manualSubmissionPending || store.analyzeInProgress || assetSyncInProgress.value) return false
  if (!store.lightingPointId) return false
  if (store.files.length && (!uploadLimits.canUpload || !effectiveLimits.value || store.files.length > effectiveLimits.value.maxFiles || store.files.some(file => file.size > effectiveLimits.value!.maxBytes))) return false
  if (store.hasQualityFail) return false
  if (requiresManualNote.value && store.manualNote.trim().length === 0) return false
  if (store.manualMode) return !(store.draftTicket && store.referenceCandidates.some((item) => item.decision !== 'pending'))
  if (!allowsTicketAction('confirm', store.draftTicket)) return false
  return store.allFaultCandidatesDisposed && store.selectedMainFaultType !== null &&
    store.retainedFaultTypes.includes(store.selectedMainFaultType)
})

const submitGateHint = computed<string>(() => {
  if (!store.lightingPointId) return '请先选择照明点位'
  if (store.files.length && (!uploadLimits.canUpload || !effectiveLimits.value)) return '请先获取图片上传限制'
  if (store.files.length && effectiveLimits.value && (store.files.length > effectiveLimits.value.maxFiles || store.files.some(file => file.size > effectiveLimits.value!.maxBytes))) return `图片最多 ${effectiveLimits.value.maxFiles} 张，单张不超过 ${formatFileSize(effectiveLimits.value.maxBytes)}，请重新选择`
  if (store.hasQualityFail) return '存在图像质量不合格的巡查照片，请重新上传后再提交'
  if (store.manualMode && store.draftTicket && store.referenceCandidates.some((item) => item.decision !== 'pending')) {
    return '已有参考候选处置，请切回 AI 候选确认模式提交草稿，或重新分析后再人工报障'
  }
  if (requiresManualNote.value && store.manualNote.trim().length === 0) {
    return `当前故障类型为「${FAULT_TYPE_LABELS[activeFaultType.value]}」，请先填写人工判定依据`
  }
  if (!store.manualMode) {
    if (!store.hasAnalyzed) return '请先完成 AI 智能分析，或切换手动填报模式'
    if (!store.draftTicket) return '本次识别未生成故障单，如现场确有异常请切换手动填报模式'
    if (!allowsTicketAction('confirm', store.draftTicket)) return '确认草稿需要该工单区域的有效巡查授权'
    if (store.allFaultCandidatesRejected && store.retainedFaultTypes.length === 0) {
      return '已剔除全部故障候选，请重新分析、人工报障，或将参考候选改判为故障'
    }
    if (!store.allFaultCandidatesDisposed) {
      return `请逐条处置全部 AI 故障候选，已处置 ${store.faultDisposedCount} / ${store.faultCandidates.length}`
    }
    if (!store.selectedMainFaultType || !store.retainedFaultTypes.includes(store.selectedMainFaultType)) {
      return '请选择保留候选中的工单主故障类型'
    }
  }
  return ''
})

function syncRegionFromPoint(): void {
  if (!store.lightingPointId) {
    store.regionId = null
    return
  }
  const pt = metadataStore.points.find((p) => p.id === store.lightingPointId)
  if (pt) {
    store.regionId = pt.region_id
  }
}

watch(
  () => [store.lightingPointId, store.regionId, store.facilityAssetId, store.sceneLightingHint, store.files],
  () => {
    analyzeSubmit.value.resetKey()
  },
)

watch(() => authStore.account?.id, () => { store.restoreAnalysisRecovery() }, { immediate: true, flush: 'sync' })

onMounted(async () => {
  if (!uploadLimits.canUpload) void loadUploadLimits()
  const isCurrent = captureContext()
  const point = pointRevision
  await Promise.all([metadataStore.loadPoints(), metadataStore.loadAssets()])
  if (isCurrent() && point === pointRevision) syncRegionFromPoint()
})

onBeforeRouteLeave(async () => {
  if (!authStore.isAuthenticated || submitting.value || submittedSuccess.value) {
    return true
  }
  const hasUnsaved =
    store.files.length > 0 ||
    store.evidences.length > 0 ||
    store.faultDisposedCount > 0 ||
    store.description.trim().length > 0 ||
    store.manualNote.trim().length > 0
  if (!hasUnsaved) return true
  const isCurrent = captureContext()
  const revision = contextRevision.value
  const confirmed = await confirmAction({ title: '离开确认', content: '当前有未提交的巡查图片或候选处置记录，确定离开本页吗？', okText: '离开', cancelText: '留下' })
  return confirmed && isCurrent() && revision === contextRevision.value
})

// AI 分析草稿与候选处置绑定分析时的点位（Lead 裁决方案 b）：
// 换点必须显式作废草稿；取消则还原旧点位。
async function handlePointChange(pointId: number | string | null | undefined): Promise<void> {
  if (draftActionsLocked.value) return
  const numericId = typeof pointId === 'number' ? pointId : null
  const request = ++pointRequest
  const isCurrent = captureContext()
  const prev = previousPointId.value
  const draftId = store.draftTicket?.id ?? null
  const point = pointRevision
  const revision = contextRevision.value
  if (store.hasAnalyzed && numericId !== prev) {
    let confirmed = false
    try {
      confirmed = await confirmAction({ title: '更换点位确认', content: 'AI 分析草稿与候选处置记录绑定原点位；更换点位将清除本页分析结果，原草稿仍然存在。新点位需重新分析。确认更换？', okText: '清除本页结果并更换', cancelText: '取消' })
    } catch (error) {
      if (!isCurrent() || request !== pointRequest) return
      console.error('更换点位确认失败', error)
      Message.error('确认弹窗打开失败，请重试')
    }
    if (draftActionsLocked.value || !isCurrent() || request !== pointRequest || point !== pointRevision || revision !== contextRevision.value || (store.draftTicket?.id ?? null) !== draftId) return
    if (!confirmed) {
      store.lightingPointId = prev
      syncRegionFromPoint()
      return
    }
    assetRequest++
    fileRequest++
    assetSyncInProgress.value = false
    store.discardAnalysis()
  } else if (numericId !== prev) {
    assetRequest++
    fileRequest++
    assetSyncInProgress.value = false
  }
  store.lightingPointId = numericId
  store.facilityAssetId = null
  syncRegionFromPoint()
  previousPointId.value = numericId
}

// 设施资产是草稿绑定字段而非视觉输入：草稿已生成时变更须 PATCH 同步草稿，
// 失败还原选择；未分析/人工模式仅更新本页选择，不自动猜测。
async function handleAssetChange(assetId: number | string | null | undefined): Promise<void> {
  if (draftActionsLocked.value) return
  const numericId = typeof assetId === 'number' ? assetId : null
  const request = ++assetRequest
  const draft = store.draftTicket
  if (!store.hasAnalyzed || !draft || store.manualMode || numericId === draft.facility_asset_id) {
    assetSyncInProgress.value = false
    store.facilityAssetId = numericId
    return
  }
  const session = authStore.sessionGeneration
  const pointId = store.lightingPointId
  const isCurrent = () => request === assetRequest && session === authStore.sessionGeneration && pointId === store.lightingPointId && store.draftTicket?.id === draft.id && store.hasAnalyzed && !store.manualMode
  assetSyncInProgress.value = true
  store.assetUpdatePending = true
  if (!ticketsStore.staleTicketIds.includes(draft.id)) ticketsStore.staleTicketIds.push(draft.id)
  try {
    const updated = await patchTicketApi(draft.id, { facility_asset_id: numericId })
    if (!isCurrent()) return
    store.draftTicket = updated
    store.facilityAssetId = numericId
    ticketsStore.staleTicketIds = ticketsStore.staleTicketIds.filter(id => id !== draft.id)
  } catch {
    if (isCurrent()) {
      store.facilityAssetId = draft.facility_asset_id
      if (!ticketsStore.staleTicketIds.includes(draft.id)) ticketsStore.staleTicketIds.push(draft.id)
      Message.error('资产更新结果尚未确认，请刷新工单详情')
    }
  } finally {
    if (session === authStore.sessionGeneration) store.assetUpdatePending = false
    if (request === assetRequest) assetSyncInProgress.value = false
  }
}

async function handleFileChange(event: Event): Promise<void> {
  const input = event.target as HTMLInputElement
  const limits = effectiveLimits.value
  if (draftActionsLocked.value || store.draftTicket || store.analyzeInProgress || !uploadLimits.canUpload || !limits) return
  const rawList = input.files ? Array.from(input.files) : []
  const request = ++fileRequest
  const isCurrent = captureContext()
  const point = pointRevision
  store.clearPhotoError()

  const limitError: Awaited<ReturnType<typeof validateStaticImageFiles>> | null = rawList.length > limits.maxFiles
    ? { valid: false, code: 'TOO_MANY_FILES', message: `最多上传 ${limits.maxFiles} 张图片` }
    : rawList.some(file => file.size > limits.maxBytes)
      ? { valid: false, code: 'IMAGE_SIZE_EXCEEDED', message: `单张图片不能超过 ${formatFileSize(limits.maxBytes)}` }
      : null
  validatingFiles.value++
  let check: Awaited<ReturnType<typeof validateStaticImageFiles>>
  try {
    check = limitError ?? await validateStaticImageFiles(rawList)
  } finally {
    validatingFiles.value--
  }
  if (draftActionsLocked.value || store.draftTicket || store.analyzeInProgress || !isCurrent() || request !== fileRequest || point !== pointRevision || !uploadLimits.canUpload || limits.maxFiles !== effectiveLimits.value?.maxFiles || limits.maxBytes !== effectiveLimits.value?.maxBytes) return
  if (!check.valid) {
    store.setPhotoError(check.code ?? 'UNSUPPORTED_IMAGE_FORMAT', check.message || '图片校验未通过')
    input.value = ''
    return
  }

  const revision = contextRevision.value
  if (store.hasAnalyzed) {
    const confirmed = await confirmAction({ title: '更换图片确认', content: '更换图片将清除本页分析结果和候选处置；服务端已有草稿仍然存在。确认更换？', okText: '清除本页结果并更换', cancelText: '取消' })
    if (!confirmed || !isCurrent() || request !== fileRequest || point !== pointRevision || revision !== contextRevision.value || draftActionsLocked.value || store.analyzeInProgress) {
      input.value = ''
      return
    }
  }
  store.clearPhotoError()
  store.setFiles(rawList)
}

async function removeSelectedFile(idx: number): Promise<void> {
  if (draftActionsLocked.value || store.draftTicket || store.analyzeInProgress) return
  const request = ++fileRequest
  const isCurrent = captureContext()
  const revision = contextRevision.value
  if (store.hasAnalyzed) {
    const confirmed = await confirmAction({ title: '移除图片确认', content: '移除图片将清除本页分析结果和候选处置；服务端已有草稿仍然存在。确认移除？', okText: '清除本页结果并移除', cancelText: '取消' })
    if (!confirmed || !isCurrent() || request !== fileRequest || revision !== contextRevision.value || draftActionsLocked.value || store.analyzeInProgress) return
  }
  store.removeFile(idx)
  store.clearPhotoError()
  if (fileInputRef.value) {
    fileInputRef.value.value = ''
  }
  analyzeSubmit.value.resetKey()
}

async function retryAnalysis(): Promise<void> {
  if (!store.pendingAnalysis || store.analyzeInProgress) return
  try {
    await store.analyze(store.pendingAnalysis.key)
  } catch {
    // The store retains the original operation when its result remains unknown.
  }
}

async function abandonAnalysis(): Promise<void> {
  if (store.analyzeInProgress) return
  const isCurrent = captureContext()
  const confirmed = await confirmAction({ title: '停止恢复分析', content: '服务端仍可能创建草稿或仍在处理，请先到工单列表核对；停止恢复后可能产生重复工单。确认停止恢复？', okText: '确认停止恢复', cancelText: '继续恢复' })
  if (confirmed && isCurrent() && !store.analyzeInProgress) store.abandonAnalysisRecovery()
}

async function handleAnalyze(): Promise<void> {
  if (!canAnalyze.value) return
  const isCurrent = captureContext()
  const submitter = analyzeSubmit.value
  try {
    candidateViewerRef.value?.resetViewer()
    await submitter.run((key, markReplayed) => store.analyze(key, markReplayed))
  } catch (err: unknown) {
    if (
      isCurrent() && isApiError(err) &&
      (err.error.code === 'IDEMPOTENCY_PAYLOAD_MISMATCH' ||
        err.error.code === 'IDEMPOTENCY_KEY_INVALID')
    ) {
      submitter.resetKey()
    }
  }
}

async function retryConfirm(): Promise<void> {
  const intent = confirmIntent.value
  if (!intent || intent.phase !== 'unknown' || ticketsStore.operationStorageError ||
    ticketsStore.checkingOperationIds.includes(intent.ticketId)) return
  const { ticketId } = intent
  const isCurrent = captureContext()
  try {
    const result = await ticketsStore.retryTicketIntent(ticketId)
    if (!isCurrent()) return
    if (!result || !('ticket_no' in result)) throw new Error('INVALID_CONFIRM_RESULT')
    if (store.draftTicket?.id !== ticketId) {
      Message.success(`工单 ${result.ticket_no} 已提交`)
      return
    }
    submittedSuccess.value = true
    Message.success(`工单 ${result.ticket_no} 已提交`)
    store.reset()
    await router.push(`/tickets/${result.id}`)
  } catch (error: unknown) {
    if (isCurrent()) reconcileFencedDraft(ticketId, error)
    if (isCurrent() && submittedSuccess.value) Message.error('工单已提交，但页面跳转失败')
    else if (isCurrent() && ticketsStore.ticketIntents[ticketId]?.phase === 'unknown' && !ticketsStore.operationStorageError) {
      Message.error('确认结果仍未确定，请稍后重试原请求')
    }
  }
}

function reconcileDraft(ticket: FaultTicketOut): void {
  if (store.draftTicket?.id !== ticket.id) return
  if (ticket.status !== 'AI_CANDIDATE_PENDING') {
    store.reset()
    return
  }
  store.draftTicket = ticket
  store.facilityAssetId = ticket.facility_asset_id ?? null
}

function handleRecoveryResolved(ticketId: number, status: RecoveryNotice, kind: TicketOperationKind): void {
  if (store.draftTicket?.id !== ticketId || ticketsStore.recoverableOperations[ticketId]) return
  if (ticketsStore.operationNotices[ticketId] !== status) return
  if (kind === 'confirm' && status === 'COMMITTED') {
    store.reset()
    return
  }
  const detail = ticketsStore.detail
  if (detail?.id === ticketId && staleDraftId.value === null) reconcileDraft(detail)
}

function reconcileFencedDraft(ticketId: number, error: unknown): void {
  if (!isApiError(error)) return
  const status = ticketsStore.operationNotices[ticketId]
  if ((error.error.code === 'OPERATION_FENCED' && status === 'FENCED_RESULT_UNKNOWN') ||
    (error.error.code === 'OPERATION_OLD_EPOCH' && status === 'OLD_EPOCH_RESULT_UNKNOWN')) {
    handleRecoveryResolved(ticketId, status, 'confirm')
  }
}

async function refreshDraft(): Promise<void> {
  const ticketId = staleDraftId.value
  if (ticketId === null || store.assetUpdatePending || ticketsStore.loadingDetail || ticketsStore.checkingOperationIds.includes(ticketId)) return
  const isCurrent = captureContext()
  try {
    const detail = await ticketsStore.fetchDetail(ticketId)
    if (isCurrent()) reconcileDraft(detail)
  } catch {
    if (isCurrent()) Message.error('无法刷新工单详情，请稍后重试')
  }
}

async function handleSubmit(): Promise<void> {
  if (!canSubmit.value || (!store.manualMode && !allowsTicketAction('confirm', store.draftTicket, Date.now()))) return
  const isCurrent = captureContext()
  const revision = contextRevision.value
  const point = pointRevision
  const draftId = store.draftTicket?.id
  const confirmedCount = store.faultCandidates.filter((c) => c.decision === 'confirmed').length
  const modifiedCount = store.faultCandidates.filter((c) => c.decision === 'modified').length
  const rejectedCount = store.faultCandidates.filter((c) => c.decision === 'rejected').length
  const pointDisplay = selectedPoint.value
    ? `${selectedPoint.value.point_code} · ${selectedPoint.value.name}`
    : `#${store.lightingPointId}`
  const photoCount = store.files.length || store.evidences.length

  const confirmed = await confirmAction({
    title: '提交故障工单确认',
    content: store.manualMode
      ? `将提交 1 个点位人工报障单：${pointDisplay}，附 ${photoCount} 张静态图片，故障类型：${FAULT_TYPE_LABELS[store.faultType]}，确认提交？`
      : `将提交 1 个故障点位：${pointDisplay}，附 ${photoCount} 张静态图；处置故障候选 ${store.faultCandidates.length} 条，确认 ${confirmedCount} / 修改 ${modifiedCount} / 剔除 ${rejectedCount}。确认提交并进入待派工？`,
    okText: '确认提交', cancelText: '再核对一下',
  })
  if (!confirmed || !isCurrent() || revision !== contextRevision.value || !canSubmit.value) return
  if (!store.manualMode && !allowsTicketAction('confirm', store.draftTicket, Date.now())) return

  const manual = store.manualMode
  submitting.value = true
  let replayed = false
  try {
    const created = await store.submitConfirmedOrManual(undefined, () => { replayed = true })
    if (!isCurrent() || point !== pointRevision || (manual
      ? store.lastConsumedManualTicketId !== created.id
      : revision !== contextRevision.value)) return
    submittedSuccess.value = true
    Message.success(
      replayed
        ? `工单 ${created.ticket_no} 已存在，本次为幂等重放`
        : `工单 ${created.ticket_no} 已提交`,
    )
    if (!manual) store.reset()
    await router.push(`/tickets/${created.id}`)
  } catch (err: unknown) {
    if (isCurrent() && draftId != null) reconcileFencedDraft(draftId, err)
  } finally {
    if (isCurrent() && point === pointRevision) submitting.value = false
  }
}
</script>

<template>
  <div class="inspection-page">
    <div class="tomori-page-header">
      <div><h1 class="tomori-page-title">巡查报障与静态图 AI 候选确认</h1><p class="page-sub">选择现场点位，核对影像候选，再填写故障详情并提交。</p></div>
      <div class="header-actions">
        <a-button
          data-testid="inspection-manual-mode-toggle"
          :disabled="draftActionsLocked"
          @click="store.manualMode = !store.manualMode"
        >
          {{ store.manualMode ? '切回 AI 候选确认模式' : '切换人工填报模式' }}
        </a-button>
      </div>
    </div>

    <div v-if="analysisRecoveryLocked" class="notice-box notice-box--info inspection-section" role="alert" data-testid="inspection-analysis-recovery">
      <p v-if="store.analyzeInProgress">分析请求正在处理，请稍候。</p>
      <p v-else-if="store.pendingAnalysis">上次分析结果尚未确定。请重试原请求，以找回服务端结果。</p>
      <p v-else>页面刷新后原照片无法恢复。服务端可能已有草稿，请先到工单列表核对。</p>
      <a-button v-if="store.pendingAnalysis" data-testid="inspection-analysis-retry" :disabled="store.analyzeInProgress" @click="retryAnalysis">重试原分析</a-button>
      <a-button data-testid="inspection-analysis-abandon" :disabled="store.analyzeInProgress" @click="abandonAnalysis">停止恢复</a-button>
      <router-link to="/tickets">查看工单列表</router-link>
    </div>
    <a-alert v-if="ticketsStore.operationStorageError" type="error" class="inspection-section">
      无法读取或更新待核对的工单操作，已暂停巡查写入。请检查浏览器的会话存储设置。
    </a-alert>
    <TicketOperationRecovery
      v-for="ticketId in recoveryTicketIds"
      :key="ticketId"
      :ticket-id="ticketId"
      class="inspection-section"
      @resolved="handleRecoveryResolved"
    />
    <a-alert v-if="staleDraftId !== null" type="warning" class="inspection-section">
      继续操作前，请刷新工单 #{{ staleDraftId }} 的详情。
      <a-button size="small" :loading="ticketsStore.loadingDetail" :disabled="store.assetUpdatePending || ticketsStore.checkingOperationIds.includes(staleDraftId)" @click="refreshDraft">刷新工单详情</a-button>
    </a-alert>
    <div
      v-if="confirmIntent"
      data-testid="inspection-confirm-unknown"
      class="notice-box notice-box--info inspection-section"
      role="status"
    >
      <p v-if="confirmIntent.phase === 'unknown'">上次确认请求的结果尚未确定，可查询结果或重试原请求。</p>
      <p v-else>确认请求正在处理，请稍候。</p>
      <p>工单 #{{ confirmIntent.ticketId }} 的原请求内容：</p>
      <div data-testid="inspection-confirm-payload">
        <div v-for="(line, index) in confirmIntentSummary" :key="index">{{ line }}</div>
      </div>
      <a-button
        data-testid="inspection-confirm-retry"
        type="primary"
        :disabled="confirmIntent.phase !== 'unknown' || ticketsStore.operationStorageError || ticketsStore.checkingOperationIds.includes(confirmIntent.ticketId)"
        @click="retryConfirm"
      >
        重试原确认请求
      </a-button>
    </div>
    <div v-if="!draftActionsLocked" class="workflow-overview" aria-label="巡查报障流程">
      <div><span>01</span><strong>选择点位</strong></div><div><span>02</span><strong>上传与分析</strong></div><div><span>03</span><strong>逐条复核</strong></div><div><span>04</span><strong>填写并提交</strong></div>
      <p>{{ store.manualMode ? '当前：人工填报模式' : '当前：AI 候选确认模式' }}</p>
    </div>

    <!-- Step 1: Point Selection -->
    <a-card v-if="!draftActionsLocked" class="inspection-section">
      <div class="section-head"><span class="step-index">01</span><div><h2 class="section-heading">选择照明点位</h2><p>确认故障位置，并按需要关联设施资产。</p></div></div>
      <div class="form-grid">
        <label>
          <div class="field-label">照明点位</div>
          <a-select :model-value="store.lightingPointId ?? undefined" :disabled="store.analyzeInProgress" placeholder="请选择照明点位" allow-search data-testid="inspection-pole-select" @change="(value) => handlePointChange(typeof value === 'number' ? value : null)">
            <a-option v-for="pt in visiblePoints" :key="pt.id" :value="pt.id" :data-testid="`inspection-pole-option-${pt.point_code}`">{{ pt.point_code }} · {{ pt.name }}</a-option>
          </a-select>
          <div v-if="selectedPoint" class="hint-text" style="margin-top: 6px">
            路段：{{ selectedPoint.road_name }}
            <span v-if="selectedPoint.region_name"> · 区域：{{ selectedPoint.region_name }}</span>
          </div>
        </label>

        <label>
          <div class="field-label">关联设施资产</div>
          <a-select :model-value="store.facilityAssetId ?? ''" placeholder="未选择，将按点位与故障类型分级" allow-clear allow-search :disabled="!store.lightingPointId || store.analyzeInProgress || assetSyncInProgress" @change="(value) => handleAssetChange(typeof value === 'number' ? value : null)">
            <a-option v-for="asset in pointAssets" :key="asset.id" :value="asset.id">{{ asset.asset_code }} · {{ asset.name }}</a-option>
          </a-select>
        </label>

        <label>
          <div class="field-label">巡查光照提示</div>
          <a-select v-model="store.sceneLightingHint" :disabled="store.analyzeInProgress">
            <a-option v-for="opt in SCENE_LIGHTING_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</a-option>
          </a-select>
        </label>
      </div>
    </a-card>

    <!-- Step 2: 静态巡查图片批量上传与 AI 分析 -->
    <a-card v-if="!draftActionsLocked" class="inspection-section">
      <div class="section-head"><span class="step-index">02</span><div><h2 class="section-heading">上传巡查图片并分析</h2><p v-if="uploadLimits.canUpload && effectiveLimits">可选择 1–{{ effectiveLimits.maxFiles }} 张静态图片，单张不超过 {{ formatFileSize(effectiveLimits.maxBytes) }}。</p><p v-else-if="uploadLimits.status !== 'error'">正在获取图片上传限制。</p></div></div>
      <div v-if="uploadLimits.status === 'error'" role="alert">
        上传限制获取失败，请重试。
        <a-button data-testid="inspection-upload-limits-retry" @click="loadUploadLimits">重试</a-button>
      </div>
      <p v-if="!store.lightingPointId" class="hint-text" style="margin-top: 0">
        未选择照明点位时上传控件已禁用，请先选择照明点位。
      </p>

      <p v-if="store.draftTicket" class="hint-text">已生成工单草稿，请先完成该草稿的处置；草稿关联的图片不能更换或移除。</p>
      <div class="upload-action-row">
        <input
          ref="fileInputRef"
          type="file"
          multiple
          accept="image/jpeg,image/png,image/webp"
          aria-label="上传巡查静态图片"
          class="photo-file-input"
          data-testid="inspection-photo-input"
          :disabled="!store.lightingPointId || !uploadLimits.canUpload || store.analyzeInProgress || Boolean(store.draftTicket)"
          @change="handleFileChange"
        />

        <a-button
          type="primary"
          data-testid="inspection-ai-analyze-btn"
          :disabled="!canAnalyze"
          @click="handleAnalyze"
        >
          {{ store.analyzeInProgress ? '分析中...' : effectiveLimits ? `开始智能分析 · 已选 ${store.files.length}/${effectiveLimits.maxFiles} 张` : '开始智能分析' }}
        </a-button>

        <span data-testid="inspection-ai-status" class="hint-text">
          <template v-if="store.analyzeInProgress">
            正在分析 {{ store.files.length }} 张静态巡查图片，请稍候...
          </template>
          <template v-else-if="store.visionFallback">
            视觉识别暂不可用，已开启人工报障模式
          </template>
          <template v-else-if="store.hasAnalyzed">
            已完成 {{ store.evidences.length }} 张图分析：故障候选 {{ store.faultCandidates.length }} 条，参照框 {{ store.referenceCandidates.length }} 条
          </template>
          <template v-else>
            支持静态 JPEG / PNG / WebP，单张不超过 40 MP
          </template>
        </span>
      </div>

      <div v-if="store.files.length > 0" class="file-chips">
        <div v-for="(file, idx) in store.files" :key="`${file.name}-${idx}`" class="file-chip">
          <span class="file-chip-name">{{ idx + 1 }}. {{ file.name }} · {{ formatFileSize(file.size) }}</span>
          <a-button type="text" status="danger" size="small" :disabled="store.analyzeInProgress || Boolean(store.draftTicket)" :aria-label="`移除第 ${idx + 1} 张图片 ${file.name}`" @click="removeSelectedFile(idx)">移除</a-button>
        </div>
      </div>

      <a-alert
        v-if="activePhotoError"
        data-testid="inspection-photo-error"
        :data-code="activePhotoError.code"
        :title="activePhotoError.message"
        type="error"
        :closable="false"
        show-icon
        style="margin-top: 10px"
      />

      <a-alert
        v-if="store.visionFallback"
        data-testid="inspection-vision-disabled"
        :data-code="store.visionFallback.code"
        data-fallback-action="MANUAL_REPORT"
        :title="store.visionFallback.message"
        type="info"
        :closable="false"
        show-icon
        style="margin-top: 10px"
      >
        <div>
          已开启人工报障模式，请填写故障类型与现场描述后提交，已选图片将随工单上传。
        </div>
      </a-alert>

      <a-alert
        v-if="store.hasBaselineMode"
        data-testid="inspection-baseline-banner"
        title="当前为基线识别模式，请逐条复核。"
        type="warning"
        :closable="false"
        show-icon
        style="margin-top: 10px"
      />
    </a-card>

    <InspectionCandidateViewer
      ref="candidateViewerRef"
      :draft-actions-locked="draftActionsLocked"
      :context-revision="contextRevision"
    />

    <!-- Step 4: 填写故障详情并提交 -->
    <a-card v-if="!draftActionsLocked" class="inspection-section">
      <div class="section-head"><span class="step-index">04</span><div><h2 class="section-heading">填写故障详情并提交</h2><p>记录现场情况与人工判断依据，核对后提交工单。</p></div></div>
      <div class="form-grid">
        <label>
          <div class="field-label">{{ store.manualMode ? '故障类型' : '工单主故障类型 · 从保留候选中选择' }}</div>
          <a-select v-if="store.manualMode" v-model="store.faultType" data-testid="inspection-fault-type-select"><a-option v-for="opt in FAULT_TYPE_OPTIONS" :key="opt.value" :value="opt.value">{{ opt.label }}</a-option></a-select>
          <a-select v-else :model-value="store.selectedMainFaultType ?? undefined" data-testid="inspection-fault-type-select" @change="(value) => { store.selectedMainFaultType = typeof value === 'string' ? value as FaultType : null }"><a-option v-for="type in store.retainedFaultTypes" :key="type" :value="type">{{ FAULT_TYPE_LABELS[type] }}</a-option></a-select>
        </label>

        <label><div class="field-label">工单标题</div><a-input v-model="store.title" placeholder="请输入工单标题" /></label>
      </div>

      <label style="display: block; margin-top: 12px">
        <div class="field-label">现场情况描述</div>
        <a-textarea v-model="store.description" :textarea-attrs="{ 'data-testid': 'inspection-fault-desc-input' }" placeholder="请输入现场情况描述" />
      </label>

      <div v-if="requiresManualNote" style="margin-top: 12px">
        <label>
          <div class="field-label" style="color: var(--tomori-danger)">
            人工判定依据
          </div>
          <a-textarea v-model="store.manualNote" :textarea-attrs="{ 'data-testid': 'inspection-manual-note-input' }" placeholder="请输入人工判定依据" />
        </label>
        <div v-if="store.manualNote.trim().length === 0" class="tomori-field-error">
          闪烁或电气安全隐患需先填写人工判定依据
        </div>
      </div>

      <div style="margin-top: 12px">
        <a-checkbox v-model="store.safetyFlag">标记存在紧急公共安全风险，触发特急分级</a-checkbox>
      </div>

      <div class="submit-row">
        <a-button
          type="primary" status="success"
          data-testid="inspection-submit-btn"
          :disabled="!canSubmit"
          @click="handleSubmit"
        >
          {{ submitting || store.manualSubmissionPending ? '提交中...' : store.manualMode ? '提交人工报障单' : '确认候选并提交工单' }}
        </a-button>
        <span v-if="!canSubmit && submitGateHint" class="hint-text">
          {{ submitGateHint }}
        </span>
      </div>
    </a-card>
  </div>
</template>

<style src="./inspection-report.css"></style>
