import { readonly, ref, watch } from 'vue'
import { isApiError } from '@/shared/api'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'
import {
  abandonTicketOperation,
  operationHeaders,
  persistTicketOperation,
  prepareTicketOperation,
  queryTicketOperation,
  readTicketOperations,
  removeTicketOperation,
  type TicketOperation,
} from '@/api/ticketOperation'
import { defineStore } from 'pinia'
import {
  cancelTicketApi,
  confirmTicketApi,
  getTicketDetailApi,
  listTicketsApi,
  patchTicketApi,
  regradeTicketApi,
  uploadTicketEvidencesApi,
  type ConfirmTicketPayload,
  type TicketListParams,
  type UpdateTicketDraftPayload,
} from '@/api/tickets'
import {
  submitAcceptanceApi,
  reviewResolveTicketApi,
  type AcceptanceSubmitPayload,
  type ReviewResolvePayload,
} from '@/api/operations'
import { dispatchTicketApi, reassignTicketApi, type DispatchTicketPayload, type ReassignTicketPayload } from '@/api/dispatches'
import type {
  AcceptanceResponseOut,
  EvidenceType,
  FaultEvidenceOut,
  FaultTicketDetailOut,
  FaultTicketOut,
  PriorityCode,
} from '@/shared/types'

type IntentPayloads = {
  dispatch: DispatchTicketPayload
  reassign: ReassignTicketPayload
  acceptance: AcceptanceSubmitPayload
  confirm: ConfirmTicketPayload
  cancel: string
  regrade: { priority: PriorityCode; reason: string }
  reviewResolve: ReviewResolvePayload
}

type TicketMutation = { [K in keyof IntentPayloads]: {
  kind: K
  ticketId: number
  payload: Readonly<IntentPayloads[K]>
} }[keyof IntentPayloads]

type TicketIntent = TicketMutation & {
  key?: string
  phase: 'inFlight' | 'unknown'
  owner: symbol
  sessionGeneration: number
}

const commonRejections: Readonly<Record<string, number>> = {
  TOKEN_MISSING: 401, TOKEN_INVALID: 401, TOKEN_EXPIRED: 401,
  ACCOUNT_DISABLED: 403, FORBIDDEN_ROLE: 403, RESOURCE_NOT_FOUND: 404,
  IDEMPOTENCY_KEY_REQUIRED: 400, IDEMPOTENCY_KEY_INVALID: 400, VALIDATION_ERROR: 422,
}
const dispatchRejections = {
  FORBIDDEN_REGION_SCOPE: 403, INVALID_STATE_TRANSITION: 422,
  AI_CANDIDATE_NOT_CONFIRMED: 422, DISPATCH_TECHNICIAN_NOT_ELIGIBLE: 422, TECHNICIAN_OVERLOADED: 422,
}
const intentRejections: Record<keyof IntentPayloads, Readonly<Record<string, number>>> = {
  dispatch: { ...commonRejections, ...dispatchRejections },
  reassign: { ...commonRejections, ...dispatchRejections },
  acceptance: { ...commonRejections, FORBIDDEN_REGION_SCOPE: 403, INVALID_STATE_TRANSITION: 422 },
  reviewResolve: { ...commonRejections, INVALID_STATE_TRANSITION: 422 },
  regrade: { ...commonRejections, INVALID_STATE_TRANSITION: 422 },
  confirm: { ...commonRejections, FORBIDDEN_REGION_SCOPE: 403, INVALID_STATE_TRANSITION: 422, DUPLICATE_ACTIVE_TICKET: 409, INVALID_RULE_PAYLOAD: 422 },
  cancel: { ...commonRejections, FORBIDDEN_REGION_SCOPE: 403, INVALID_STATE_TRANSITION: 422 },
}

export type TicketUploadPurpose = 'acceptance' | 'urge'
function uploadPurposeKey(ticketId: number, purpose: TicketUploadPurpose): string {
  return `${ticketId}:${purpose}`
}

export const useTicketsStore = defineStore('tickets', () => {
  const list = ref<FaultTicketOut[]>([])
  const total = ref(0)
  const detail = ref<FaultTicketDetailOut | null>(null)
  const loadingList = ref(false)
  const loadingDetail = ref(false)
  const staleTicketIds = ref<number[]>([])
  const writingTicketIds = ref<number[]>([])
  const ticketIntents = ref<Record<number, TicketIntent>>({})
  const recoverableOperations = ref<Record<number, TicketOperation>>({})
  type Receipt = 'COMMITTED' | 'ABANDONED_SAFE' | 'FENCED_RESULT_UNKNOWN' | 'OLD_EPOCH_RESULT_UNKNOWN'
  const operationNotices = ref<Record<number, Receipt>>({})
  const checkingOperationIds = ref<number[]>([])
  const operationStorageError = ref(false)
  const uploadedEvidenceByTicket = ref<Record<string, number[]>>({})
  const writeRevision = ref(0)
  const ticketVersions = new Map<number, number>()
  const writeOwners = new Map<number, symbol>()
  const latestTicketRequests = new Map<number, number>()
  let requestSequence = 0
  let detailBrowse: { ticketId: number; readBack?: Promise<FaultTicketDetailOut> } | undefined
  let latestListRequest = 0
  const filters = ref<TicketListParams>({ page: 1, page_size: 20 })
  const auth = useAuthStore()
  let sessionVersion = 0
  watch(() => auth.sessionGeneration, () => {
    sessionVersion++
    uploadedEvidenceByTicket.value = {}
    detail.value = null
    list.value = []
    total.value = 0
    filters.value = { page: 1, page_size: 20 }
    writeRevision.value = 0
    ticketVersions.clear()
    staleTicketIds.value = []
    writingTicketIds.value = []
    writeOwners.clear()
    detailBrowse = undefined
    latestListRequest = ++requestSequence
    latestTicketRequests.clear()
    loadingDetail.value = false
    loadingList.value = false
  }, { flush: 'sync' })

  watch([() => auth.sessionGeneration, () => auth.meLoaded && auth.isAuthenticated ? auth.account?.id : undefined], ([, owner]) => {
    ticketIntents.value = {}
    recoverableOperations.value = {}
    checkingOperationIds.value = []
    operationNotices.value = {}
    operationStorageError.value = false
    if (owner === undefined) return
    try {
      for (const operation of readTicketOperations(owner)) {
        recoverableOperations.value[Number(operation.ticket)] = operation
      }
    } catch {
      operationStorageError.value = true
    }
  }, { immediate: true, flush: 'sync' })

  async function fetchList(override?: TicketListParams): Promise<void> {
    const session = sessionVersion
    const request = ++requestSequence
    latestListRequest = request
    loadingList.value = true
    try {
      const merged = { ...filters.value, ...override }
      filters.value = merged
      const res = await listTicketsApi(merged)
      if (session !== sessionVersion || request !== latestListRequest) return
      list.value = res.items
      total.value = res.total
    } finally {
      if (session === sessionVersion && request === latestListRequest) loadingList.value = false
    }
  }

  async function readTicketDetail(ticketId: number, background = false): Promise<FaultTicketDetailOut> {
    const request = ++requestSequence
    latestTicketRequests.set(ticketId, request)
    const version = ticketVersions.get(ticketId) ?? 0
    const session = sessionVersion
    const data = background
      ? await getTicketDetailApi(ticketId, { metaFlags: { skipGlobalErrorBanner: true } })
      : await getTicketDetailApi(ticketId)
    if (data?.id !== ticketId || typeof data.status !== 'string') throw new Error('工单详情响应无效')
    if (session !== sessionVersion || version !== (ticketVersions.get(ticketId) ?? 0) || latestTicketRequests.get(ticketId) !== request) {
      throw new Error('STALE_TICKET_RESPONSE')
    }
    staleTicketIds.value = staleTicketIds.value.filter(id => id !== ticketId)
    return data
  }

  async function fetchDetail(ticketId: number): Promise<FaultTicketDetailOut> {
    const browse: NonNullable<typeof detailBrowse> = { ticketId }
    detailBrowse = browse
    loadingDetail.value = true
    try {
      const data = await readTicketDetail(ticketId).catch((error: unknown) => {
        if (detailBrowse === browse && browse.readBack) return browse.readBack
        throw error
      })
      if (detailBrowse !== browse) throw new Error('STALE_TICKET_RESPONSE')
      detail.value = data
      return data
    } finally {
      if (detailBrowse === browse) {
        browse.readBack = undefined
        loadingDetail.value = false
      }
    }
  }

  function ensureFresh(ticketId: number): void {
    if (operationStorageError.value) throw new Error('无法读取待核对工单操作，请检查会话存储并重新加载')
    if (ticketIntents.value[ticketId] || recoverableOperations.value[ticketId] || checkingOperationIds.value.includes(ticketId)) throw new Error('TICKET_INTENT_PENDING')
    if (staleTicketIds.value.includes(ticketId) || writingTicketIds.value.includes(ticketId)) throw new Error('TICKET_REFRESH_REQUIRED')
  }

  function releaseWrite(ticketId: number, owner: symbol | undefined): void {
    if (owner && writeOwners.get(ticketId) === owner) {
      writeOwners.delete(ticketId)
      writingTicketIds.value = writingTicketIds.value.filter((id) => id !== ticketId)
    }
  }

  async function runWrite<T>(ticketId: number, write: () => Promise<T>, intentOwner?: symbol): Promise<T> {
    if (intentOwner) {
      if (ticketIntents.value[ticketId]?.owner !== intentOwner || writingTicketIds.value.includes(ticketId)) throw new Error('TICKET_INTENT_PENDING')
    } else {
      ensureFresh(ticketId)
    }
    const session = sessionVersion
    const owner = Symbol('ticket-write')
    writeOwners.set(ticketId, owner)
    writingTicketIds.value.push(ticketId)
    try {
      const result = await write()
      if (session !== sessionVersion) throw new Error('STALE_SESSION')
      writeRevision.value++
      return result
    } catch (error) {
      releaseWrite(ticketId, owner)
      throw error
    }
  }

  async function refreshAfterWrite(ticketId: number): Promise<void> {
    const owner = writeOwners.get(ticketId)
    ticketVersions.set(ticketId, (ticketVersions.get(ticketId) ?? 0) + 1)
    if (!staleTicketIds.value.includes(ticketId)) staleTicketIds.value.push(ticketId)
    const browse = detailBrowse
    const session = sessionVersion
    const readBack = readTicketDetail(ticketId, true)
    if (browse?.ticketId === ticketId && loadingDetail.value) browse.readBack = readBack
    try {
      const data = await readBack
      if (session === sessionVersion && detailBrowse === browse && (!browse || browse.ticketId === ticketId)) {
        detail.value = data
      }
    } catch (error) {
      if (session === sessionVersion && detailBrowse === browse && browse?.ticketId === ticketId &&
          isApiError(error) && error.httpStatus !== 401) {
        useErrorBannerStore().showFromApiError(error)
      }
    } finally {
      releaseWrite(ticketId, owner)
    }
  }

  // Preserve fields confirmed by the write response until the full detail reloads.
  function mergeTicketOut(updated: FaultTicketOut): void {
    if (detail.value?.id === updated.id) {
      detail.value = { ...detail.value, ...updated }
    }
  }

  async function uploadEvidence(ticketId: number, files: File[], evidenceType: EvidenceType, purpose: TicketUploadPurpose): Promise<FaultEvidenceOut[]> {
    const session = sessionVersion
    const result = await runWrite(ticketId, () => uploadTicketEvidencesApi(ticketId, files, evidenceType))
    if (session !== sessionVersion) throw new Error('STALE_SESSION')
    const ids = result.map((ev) => ev.id)
    const key = uploadPurposeKey(ticketId, purpose)
    uploadedEvidenceByTicket.value[key] = [...(uploadedEvidenceByTicket.value[key] ?? []), ...ids]
    await refreshAfterWrite(ticketId)
    return result
  }

  function getUploadedEvidence(ticketId: number, purpose: TicketUploadPurpose): number[] {
    return uploadedEvidenceByTicket.value[uploadPurposeKey(ticketId, purpose)] ?? []
  }

  function clearUploadedEvidence(ticketId: number, purpose: TicketUploadPurpose): void {
    delete uploadedEvidenceByTicket.value[uploadPurposeKey(ticketId, purpose)]
  }

  async function updateDraft(ticketId: number, payload: UpdateTicketDraftPayload): Promise<FaultTicketOut> {
    const session = sessionVersion
    const result = await runWrite(ticketId, () => patchTicketApi(ticketId, payload))
    if (session !== sessionVersion) throw new Error('STALE_SESSION')
    mergeTicketOut(result)
    await refreshAfterWrite(ticketId)
    return result
  }

  async function confirm(
    ticketId: number,
    payload: ConfirmTicketPayload,
    onReplay?: () => void,
  ): Promise<FaultTicketOut> {
    const decisions = payload.candidate_decisions.map((decision) => Object.freeze({ ...decision }))
    Object.freeze(decisions)
    const snapshot = Object.freeze({ ...payload, candidate_decisions: decisions })
    return await startTicketIntent({ kind: 'confirm', ticketId, payload: snapshot }, onReplay) as FaultTicketOut
  }

  async function cancel(
    ticketId: number,
    cancelReason: string,
    onReplay?: () => void,
  ): Promise<FaultTicketOut> {
    return await startTicketIntent({ kind: 'cancel', ticketId, payload: cancelReason }, onReplay) as FaultTicketOut
  }

  async function regrade(
    ticketId: number,
    payload: { priority: PriorityCode; reason: string },
    onReplay?: () => void,
  ): Promise<FaultTicketOut> {
    return await startTicketIntent({ kind: 'regrade', ticketId, payload: Object.freeze({ ...payload }) }, onReplay) as FaultTicketOut
  }

  async function executeTicketIntent(intent: TicketIntent, onReplay?: () => void, retry = false): Promise<AcceptanceResponseOut | FaultTicketOut | undefined> {
    const { ticketId, owner, sessionGeneration } = intent
    const operation = recoverableOperations.value[ticketId]
    if (!operation || operation.key !== intent.key || operation.owner !== String(auth.account?.id) || !auth.meLoaded) {
      throw new Error('TICKET_INTENT_NOT_RETRYABLE')
    }
    const config = { headers: operationHeaders(operation), sessionGeneration }
    const replay = () => {
      if (auth.sessionGeneration === sessionGeneration && ticketIntents.value[ticketId]?.owner === owner) onReplay?.()
    }
    try {
      if (intent.kind === 'acceptance') {
        const result = await runWrite(ticketId, () => submitAcceptanceApi(ticketId, intent.payload, config, replay), owner)
        if (auth.sessionGeneration !== sessionGeneration || ticketIntents.value[ticketId]?.owner !== owner) throw new Error('STALE_SESSION')
        forgetOperation(ticketId, operation)
        mergeTicketOut(result.ticket)
        clearUploadedEvidence(ticketId, 'acceptance')
        await refreshAfterWrite(ticketId)
        return result
      }
      if (intent.kind !== 'dispatch' && intent.kind !== 'reassign') {
        const result = await runWrite(ticketId, () => {
          switch (intent.kind) {
            case 'confirm': return confirmTicketApi(ticketId, intent.payload, config, replay)
            case 'cancel': return cancelTicketApi(ticketId, intent.payload, config, replay)
            case 'regrade': return regradeTicketApi(ticketId, intent.payload, config, replay)
            case 'reviewResolve': return reviewResolveTicketApi(ticketId, intent.payload, config, replay)
            default: throw new Error('INVALID_TICKET_INTENT')
          }
        }, owner)
        if (auth.sessionGeneration !== sessionGeneration || ticketIntents.value[ticketId]?.owner !== owner) throw new Error('STALE_SESSION')
        forgetOperation(ticketId, operation)
        mergeTicketOut(result)
        if (intent.kind === 'reviewResolve') clearUploadedEvidence(ticketId, 'urge')
        await refreshAfterWrite(ticketId)
        return result
      }
      const result = await runWrite(ticketId, () => intent.kind === 'dispatch'
        ? dispatchTicketApi(ticketId, intent.payload, config, replay)
        : reassignTicketApi(ticketId, intent.payload, config, replay), owner)
      if (auth.sessionGeneration !== sessionGeneration || ticketIntents.value[ticketId]?.owner !== owner) throw new Error('STALE_SESSION')
      forgetOperation(ticketId, operation)
      if (detail.value?.id === result.ticket_id && result.ticket_status) {
        detail.value = { ...detail.value, status: result.ticket_status, priority: result.ticket_priority ?? detail.value.priority }
      }
      await refreshAfterWrite(ticketId)
      return undefined
    } catch (error) {
      const current = ticketIntents.value[ticketId]
      if (auth.sessionGeneration === sessionGeneration && current?.owner === owner) {
        const rejected = !retry && isApiError(error) && error.standardResponse === true &&
          intentRejections[intent.kind][error.error.code] === error.httpStatus
        const receipt = fencedReceipt(error)
        if (receipt) {
          await finishRecovery(ticketId, operation, receipt)
        } else if (rejected) {
          forgetOperation(ticketId, operation)
        } else {
          ticketIntents.value[ticketId] = { ...current, phase: 'unknown' }
        }
      }
      throw error
    }
  }

  function forgetOperation(ticketId: number, operation: TicketOperation): void {
    try {
      removeTicketOperation(operation)
    } catch (error) {
      operationStorageError.value = true
      releaseWrite(ticketId, writeOwners.get(ticketId))
      throw error
    }
    delete ticketIntents.value[ticketId]
    delete recoverableOperations.value[ticketId]
  }

  function fencedReceipt(error: unknown): Receipt | undefined {
    if (!isApiError(error) || !error.standardResponse || error.httpStatus !== 409) return
    const status = error.error.details?.operation_status
    if (status === 'FENCED_RESULT_UNKNOWN' && error.error.code === 'OPERATION_FENCED') return status
    if (status === 'OLD_EPOCH_RESULT_UNKNOWN' && error.error.code === 'OPERATION_OLD_EPOCH') return status
  }

  async function finishRecovery(ticketId: number, operation: TicketOperation, receipt: Receipt): Promise<void> {
    forgetOperation(ticketId, operation)
    operationNotices.value[ticketId] = receipt
    if (receipt === 'COMMITTED') {
      writeRevision.value++
      if (operation.kind === 'acceptance') clearUploadedEvidence(ticketId, 'acceptance')
      if (operation.kind === 'reviewResolve') clearUploadedEvidence(ticketId, 'urge')
    }
    await refreshAfterWrite(ticketId)
  }

  async function recoverTicketOperation(ticketId: number, abandon = false): Promise<Receipt | 'UNKNOWN'> {
    const operation = recoverableOperations.value[ticketId]
    const session = auth.sessionGeneration
    if (!operation || operation.owner !== String(auth.account?.id) || !auth.meLoaded || !auth.isAuthenticated) throw new Error('STALE_SESSION')
    if (ticketIntents.value[ticketId]?.phase === 'inFlight' || checkingOperationIds.value.includes(ticketId)) throw new Error('TICKET_INTENT_PENDING')
    checkingOperationIds.value.push(ticketId)
    try {
      let receipt: Receipt | 'UNKNOWN'
      try {
        const response = abandon ? await abandonTicketOperation(operation, session) : await queryTicketOperation(operation, session)
        receipt = response.status
      } catch (error) {
        const fenced = fencedReceipt(error)
        if (!fenced) throw error
        receipt = fenced
      }
      if (session !== auth.sessionGeneration || recoverableOperations.value[ticketId]?.key !== operation.key) throw new Error('STALE_SESSION')
      if (receipt !== 'UNKNOWN') await finishRecovery(ticketId, operation, receipt)
      if (session !== auth.sessionGeneration) throw new Error('STALE_SESSION')
      return receipt
    } finally {
      if (session === auth.sessionGeneration) checkingOperationIds.value = checkingOperationIds.value.filter(id => id !== ticketId)
    }
  }

  async function startTicketIntent(mutation: TicketMutation, onReplay?: () => void): Promise<AcceptanceResponseOut | FaultTicketOut | undefined> {
    const intent: TicketIntent = { ...mutation, phase: 'inFlight', owner: Symbol('ticket-intent'), sessionGeneration: auth.sessionGeneration }
    const { ticketId, sessionGeneration } = intent
    ensureFresh(ticketId)
    const ownerId = auth.account?.id
    if (!auth.meLoaded || !auth.isAuthenticated || ownerId === undefined) throw new Error('请重新核对当前登录账号后再提交')
    ticketIntents.value[ticketId] = intent
    try {
      const operation = await prepareTicketOperation(ownerId, ticketId, intent.kind, sessionGeneration)
      if (auth.sessionGeneration !== sessionGeneration || !auth.meLoaded || !auth.isAuthenticated ||
          auth.account?.id !== ownerId || ticketIntents.value[ticketId]?.owner !== intent.owner) throw new Error('STALE_SESSION')
      try {
        persistTicketOperation(operation)
      } catch (error) {
        operationStorageError.value = true
        throw error
      }
      recoverableOperations.value[ticketId] = operation
      intent.key = operation.key
      ticketIntents.value[ticketId] = { ...intent }
    } catch (error) {
      if (auth.sessionGeneration === sessionGeneration && ticketIntents.value[ticketId]?.owner === intent.owner) delete ticketIntents.value[ticketId]
      throw error
    }
    return executeTicketIntent(intent, onReplay)
  }

  function dispatch(ticketId: number, payload: DispatchTicketPayload, onReplay?: () => void): Promise<void> {
    return startTicketIntent({ kind: 'dispatch', ticketId, payload: Object.freeze({ ...payload }) }, onReplay).then(() => undefined)
  }

  function reassign(ticketId: number, payload: ReassignTicketPayload, onReplay?: () => void): Promise<void> {
    return startTicketIntent({ kind: 'reassign', ticketId, payload: Object.freeze({ ...payload }) }, onReplay).then(() => undefined)
  }

  function retryTicketIntent(ticketId: number, onReplay?: () => void): Promise<AcceptanceResponseOut | FaultTicketOut | undefined> {
    const intent = ticketIntents.value[ticketId]
    if (!intent || intent.phase !== 'unknown' || operationStorageError.value || checkingOperationIds.value.includes(ticketId)) throw new Error('TICKET_INTENT_NOT_RETRYABLE')
    const retry: TicketIntent = { ...intent, phase: 'inFlight' }
    ticketIntents.value[ticketId] = retry
    return executeTicketIntent(retry, onReplay, true)
  }

  async function submitAcceptance(
    ticketId: number,
    payload: AcceptanceSubmitPayload,
    onReplay?: () => void,
  ): Promise<AcceptanceResponseOut> {
    const evidenceIds = payload.evidence_ids ? [...payload.evidence_ids] : undefined
    if (evidenceIds) Object.freeze(evidenceIds)
    const snapshot = Object.freeze({ ...payload, ...(evidenceIds ? { evidence_ids: evidenceIds } : {}) })
    const result = await startTicketIntent({ kind: 'acceptance', ticketId, payload: snapshot }, onReplay)
    if (!result) throw new Error('INVALID_ACCEPTANCE_RESPONSE')
    return result as AcceptanceResponseOut
  }

  async function reviewResolve(
    ticketId: number,
    payload: ReviewResolvePayload,
    onReplay?: () => void,
  ): Promise<FaultTicketOut> {
    const evidenceIds = payload.urge_evidence_ids ? [...payload.urge_evidence_ids] : undefined
    if (evidenceIds) Object.freeze(evidenceIds)
    const snapshot = Object.freeze({ ...payload, ...(evidenceIds ? { urge_evidence_ids: evidenceIds } : {}) })
    return await startTicketIntent({ kind: 'reviewResolve', ticketId, payload: snapshot }, onReplay) as FaultTicketOut
  }

  return {
    list,
    total,
    detail,
    loadingList,
    loadingDetail,
    staleTicketIds,
    writingTicketIds,
    ticketIntents: readonly(ticketIntents),
    retryTicketIntent,
    recoverableOperations: readonly(recoverableOperations),
    checkingOperationIds: readonly(checkingOperationIds),
    operationNotices: readonly(operationNotices),
    operationStorageError: readonly(operationStorageError),
    recoverTicketOperation,
    uploadedEvidenceByTicket,
    writeRevision,
    filters,
    fetchList,
    fetchDetail,
    uploadEvidence,
    getUploadedEvidence,
    clearUploadedEvidence,
    updateDraft,
    confirm,
    cancel,
    regrade,
    dispatch,
    reassign,
    submitAcceptance,
    reviewResolve,
  }
})
