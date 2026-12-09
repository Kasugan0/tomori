import { computed, ref, watch } from 'vue'
import { useAuthStore } from '@/stores/auth'
import { useTicketsStore } from '@/stores/tickets'
import { defineStore } from 'pinia'
import {
  analyzeAiCandidatesApi,
  createManualTicketJsonApi,
  createManualTicketMultipartApi,
  type CreateManualTicketJsonPayload,
} from '@/api/tickets'
import { isApiError } from '@/shared/api'
import { generateUuidV4 } from '@/shared/idempotency'
import { sha256 } from '@/shared/sha256'
import type {
  AiCandidatesResponseOut,
  CandidateDecision,
  FaultCandidateOut,
  FaultCandidateResultOut,
  FaultEvidenceOut,
  FaultTicketOut,
  FaultType,
  SceneLightingHint,
} from '@/shared/types'

export interface CandidateDecisionEntry {
  decision: CandidateDecision
  editedFaultType?: FaultType
  editedNote?: string
}

export interface FlattenedCandidateItem {
  flatIndex: number
  evidenceIndex: number
  evidenceId: number
  analysisId: string
  candidate: FaultCandidateOut
  decision: CandidateDecision
  editedFaultType?: FaultType
  editedNote?: string
}

export const useInspectionStore = defineStore('inspection', () => {
  const lightingPointId = ref<number | null>(null)
  const regionId = ref<number | null>(null)
  const facilityAssetId = ref<number | null>(null)
  const sceneLightingHint = ref<SceneLightingHint>('auto')
  const files = ref<File[]>([])
  const evidences = ref<Array<FaultEvidenceOut & Partial<FaultCandidateResultOut>>>([])
  const draftTicket = ref<FaultTicketOut | null>(null)
  const decisions = ref<Record<string, CandidateDecisionEntry>>({})

  const manualMode = ref(false)
  const faultType = ref<FaultType>('LAMP_OUT')
  const selectedMainFaultType = ref<FaultType | null>(null)
  const title = ref('')
  const description = ref('')
  const manualNote = ref('')
  const safetyFlag = ref(false)
  const showReferenceBoxes = ref(true)

  const photoError = ref<{ code: string; message: string } | null>(null)
  const visionFallback = ref<{ code: string; message: string } | null>(null)
  const analyzeInProgress = ref(false)
  const assetUpdatePending = ref(false)
  const hasAnalyzed = ref(false)

  const auth = useAuthStore()
  const tickets = useTicketsStore()
  let analysisSequence = 0
  let manualDraftRevision = 0
  const pendingManualKeys = new Map<string, string>()
  const completedManualTickets = new Map<string, FaultTicketOut>()
  const manualSubmissionPending = ref(false)
  const lastConsumedManualTicketId = ref<number | null>(null)
  const pendingAnalysis = ref<{ key: string; params: Parameters<typeof analyzeAiCandidatesApi>[0]; unknown: boolean } | null>(null)
  const analysisRecoveryAfterRefresh = ref(false)
  const analysisMarkerKey = () => auth.account?.id == null ? null : `inspection-analysis-pending:${auth.account.id}`

  function restoreAnalysisRecovery(): void {
    const key = analysisMarkerKey()
    analysisRecoveryAfterRefresh.value = Boolean(key && sessionStorage.getItem(key)) && !pendingAnalysis.value
  }

  function clearAnalysisMarker(): void {
    const key = analysisMarkerKey()
    if (key) sessionStorage.removeItem(key)
    analysisRecoveryAfterRefresh.value = false
  }

  watch([
    lightingPointId, facilityAssetId, faultType, title, description, manualNote, safetyFlag,
    manualMode, files, evidences, draftTicket, hasAnalyzed, decisions,
  ], () => { manualDraftRevision++ }, { deep: true, flush: 'sync' })

  watch(() => auth.sessionGeneration, () => {
    pendingManualKeys.clear()
    completedManualTickets.clear()
    manualSubmissionPending.value = false
    lastConsumedManualTicketId.value = null
    pendingAnalysis.value = null
    analysisRecoveryAfterRefresh.value = false
    assetUpdatePending.value = false
    reset()
    lightingPointId.value = null
    regionId.value = null
    facilityAssetId.value = null
    sceneLightingHint.value = 'auto'
    analyzeInProgress.value = false
  }, { flush: 'sync' })

  const flattenedCandidates = computed<FlattenedCandidateItem[]>(() => {
    const out: FlattenedCandidateItem[] = []
    let flatIndex = 0
    evidences.value.forEach((ev, evidenceIndex) => {
      const result: FaultCandidateResultOut | null | undefined = ev.ai_result_json ?? (ev.candidates ? (ev as FaultCandidateResultOut) : null)
      const list = result?.candidates ?? []
      const analysisId = result?.analysis_id ?? ev.analysis_id ?? String(ev.id)
      for (const candidate of list) {
        const key = `${ev.id}:${candidate.candidate_id}`
        const entry = decisions.value[key] ?? { decision: 'pending' }
        out.push({
          flatIndex,
          evidenceIndex,
          evidenceId: ev.id,
          analysisId,
          candidate,
          decision: entry.decision,
          editedFaultType: entry.editedFaultType,
          editedNote: entry.editedNote,
        })
        flatIndex += 1
      }
    })
    return out
  })

  const faultCandidates = computed(() =>
    flattenedCandidates.value.filter((item) => item.candidate.is_fault_candidate),
  )

  const retainedFaultTypes = computed<FaultType[]>(() => {
    const types = flattenedCandidates.value.map((item) => {
      if (item.decision === 'confirmed' && item.candidate.is_fault_candidate) return item.candidate.candidate_fault_type
      if (item.decision === 'modified') return item.editedFaultType
      return null
    })
    return [...new Set(types.filter((type): type is FaultType => type != null))]
  })

  const referenceCandidates = computed(() =>
    flattenedCandidates.value.filter((item) => !item.candidate.is_fault_candidate),
  )

  const hasBaselineMode = computed(() =>
    evidences.value.some((ev) => {
      const res = ev.ai_result_json ?? ev
      return res.inference_mode === 'baseline_pretrained_opencv' || ev.ai_is_baseline_mode === true
    }),
  )

  const hasQualityFail = computed(() =>
    evidences.value.some((ev) => {
      const res = ev.ai_result_json ?? ev
      return res.image_quality?.quality_grade === 'fail'
    }),
  )

  const isAllReferenceOrEmpty = computed(
    () => hasAnalyzed.value && draftTicket.value === null && faultCandidates.value.length === 0,
  )

  const faultDisposedCount = computed(
    () => faultCandidates.value.filter((item) => item.decision !== 'pending').length,
  )

  const allFaultCandidatesDisposed = computed(
    () => faultCandidates.value.every((item) => item.decision !== 'pending'),
  )

  const allFaultCandidatesRejected = computed(
    () =>
      faultCandidates.value.length > 0 &&
      faultCandidates.value.every((item) => item.decision === 'rejected'),
  )

  function setFiles(nextFiles: File[]): void {
    if (files.value.length === nextFiles.length && files.value.every((file, index) => file === nextFiles[index])) return
    if (pendingAnalysis.value || analysisRecoveryAfterRefresh.value) throw new Error('ANALYSIS_RESULT_UNKNOWN')
    if (draftTicket.value) throw new Error('ANALYSIS_DRAFT_EXISTS')
    discardAnalysis()
    files.value = [...nextFiles]
  }

  function removeFile(idx: number): void {
    if (idx < 0 || idx >= files.value.length) return
    setFiles(files.value.filter((_, i) => i !== idx))
  }

  function clearPhotoError(): void {
    photoError.value = null
  }

  function setPhotoError(code: string, message: string): void {
    photoError.value = { code, message }
  }

  function applyAnalysisResponse(res: AiCandidatesResponseOut): void {
    draftTicket.value = res.ticket
    evidences.value = res.evidences
    hasAnalyzed.value = true
    visionFallback.value = null
    decisions.value = {}
    selectedMainFaultType.value = null

    for (const ev of res.evidences) {
      const result = ev.ai_result_json ?? (ev.candidates ? (ev as FaultCandidateResultOut) : null)
      for (const cand of result?.candidates ?? []) {
        decisions.value[`${ev.id}:${cand.candidate_id}`] = { decision: 'pending' }
      }
    }

    if (res.ticket) {
      faultType.value = res.ticket.fault_type
      title.value = res.ticket.title
      description.value = res.ticket.description ?? ''
    } else {
      const firstSuggestion = res.evidences
        .map((ev) => (ev.ai_result_json ?? ev).primary_fault_type_suggestion)
        .find((s) => s !== null && s !== undefined)
      if (firstSuggestion) {
        faultType.value = firstSuggestion
      }
    }
  }

  function resumeDraft(ticket: FaultTicketOut, draftEvidences: FaultEvidenceOut[]): void {
    reset()
    lightingPointId.value = ticket.lighting_point_id
    regionId.value = ticket.region_id
    facilityAssetId.value = ticket.facility_asset_id
    applyAnalysisResponse({ ticket, evidences: draftEvidences.map((ev) => ({ ...ev, analysis_id: ev.analysis_id ?? String(ev.id) })) })
  }

  async function analyze(idempotencyKey: string, onReplay?: () => void): Promise<AiCandidatesResponseOut> {
    const session = auth.sessionGeneration
    if (analyzeInProgress.value || analysisRecoveryAfterRefresh.value) throw new Error('ANALYSIS_RESULT_UNKNOWN')
    if (!pendingAnalysis.value) {
      const markerKey = analysisMarkerKey()
      if (markerKey) sessionStorage.setItem(markerKey, 'pending')
      pendingAnalysis.value = {
        key: idempotencyKey,
        unknown: false,
        params: {
          files: [...files.value],
          lighting_point_id: lightingPointId.value ?? undefined,
          region_id: regionId.value ?? undefined,
          facility_asset_id: facilityAssetId.value ?? undefined,
          scene_lighting_hint: sceneLightingHint.value,
        },
      }
    }
    const intent = pendingAnalysis.value
    const request = ++analysisSequence
    analyzeInProgress.value = true
    visionFallback.value = null
    photoError.value = null
    try {
      const res = await analyzeAiCandidatesApi(
        intent.params,
        intent.key,
        () => { if (session === auth.sessionGeneration && request === analysisSequence) onReplay?.() },
      )
      if (session !== auth.sessionGeneration || request !== analysisSequence) throw new Error('STALE_ANALYSIS')
      applyAnalysisResponse(res)
      clearAnalysisMarker()
      pendingAnalysis.value = null
      return res
    } catch (err) {
      if (session === auth.sessionGeneration && request === analysisSequence && isApiError(err)) {
        const code = err.error.code
        if (!intent.unknown && ((err.httpStatus < 500 && err.httpStatus !== 408 && code !== 'IDEMPOTENCY_REQUEST_IN_PROGRESS') ||
          ['VISION_DISABLED', 'VISION_TIMEOUT', 'VISION_INFERENCE_FAILED'].includes(code))) {
          clearAnalysisMarker()
          pendingAnalysis.value = null
        }
        if (!pendingAnalysis.value && err.httpStatus === 503 && (code === 'VISION_DISABLED' || code === 'VISION_TIMEOUT' || code === 'VISION_INFERENCE_FAILED')) {
          visionFallback.value = {
            code,
            message: err.error.message || '智能识别当前不可用，请切换手动填报',
          }
          manualMode.value = true
        } else if (
          code === 'UNSUPPORTED_IMAGE_FORMAT' ||
          code === 'MEDIA_VIDEO_STREAM_FORBIDDEN' ||
          code === 'IMAGE_SIZE_EXCEEDED' ||
          code === 'IMAGE_PIXEL_LIMIT_EXCEEDED' ||
          code === 'TOO_MANY_FILES' ||
          code === 'NO_FILES'
        ) {
          photoError.value = {
            code,
            message: err.error.message || code,
          }
        }
      }
      if (session === auth.sessionGeneration && request === analysisSequence && pendingAnalysis.value === intent) intent.unknown = true
      throw err
    } finally {
      if (session === auth.sessionGeneration && request === analysisSequence) analyzeInProgress.value = false
    }
  }

  function decideCandidate(
    evidenceId: number,
    candidateId: string,
    decision: CandidateDecision,
    editedFaultType?: FaultType,
    editedNote?: string,
  ): void {
    const key = `${evidenceId}:${candidateId}`
    decisions.value[key] = { decision, editedFaultType, editedNote }
    selectedMainFaultType.value = null
  }

  async function submitConfirmedOrManual(
    idempotencyKey?: string,
    onReplay?: () => void,
  ): Promise<FaultTicketOut> {
    if (pendingAnalysis.value || analysisRecoveryAfterRefresh.value || analyzeInProgress.value) throw new Error('ANALYSIS_RESULT_UNKNOWN')
    if (assetUpdatePending.value) throw new Error('ASSET_UPDATE_PENDING')
    if (draftTicket.value && manualMode.value && (tickets.ticketIntents[draftTicket.value.id] || tickets.recoverableOperations[draftTicket.value.id])) {
      throw new Error('TICKET_INTENT_PENDING')
    }
    if (draftTicket.value && !manualMode.value) {
      const ticketId = draftTicket.value.id
      const session = auth.sessionGeneration
      const intent = tickets.ticketIntents[ticketId]
      if (intent) {
        if (intent.kind !== 'confirm' || intent.phase !== 'unknown') throw new Error('TICKET_INTENT_PENDING')
        const result = await tickets.retryTicketIntent(ticketId, onReplay)
        if (session !== auth.sessionGeneration) throw new Error('STALE_SESSION')
        return result as FaultTicketOut
      }
      if (!allFaultCandidatesDisposed.value || !selectedMainFaultType.value || !retainedFaultTypes.value.includes(selectedMainFaultType.value)) {
        throw new Error('CANDIDATE_DECISIONS_INCOMPLETE')
      }
      const candidateDecisions = flattenedCandidates.value.filter((item) => item.candidate.is_fault_candidate || item.decision !== 'pending').map((item) => {
        if (item.decision === 'pending') throw new Error('CANDIDATE_DECISIONS_INCOMPLETE')
        if (item.decision === 'modified') {
          if (!item.editedFaultType) throw new Error('CANDIDATE_DECISIONS_INCOMPLETE')
          return { evidence_id: item.evidenceId, candidate_id: item.candidate.candidate_id, decision: item.decision, fault_type: item.editedFaultType, manual_note: item.editedNote }
        }
        return { evidence_id: item.evidenceId, candidate_id: item.candidate.candidate_id, decision: item.decision }
      })
      const result = await tickets.confirm(
        ticketId,
        {
          candidate_decisions: candidateDecisions,
          fault_type: selectedMainFaultType.value,
          safety_flag: safetyFlag.value,
          manual_note: manualNote.value.trim() || undefined,
          title: title.value.trim() || undefined,
          description: description.value.trim() || null,
        },
        onReplay,
      )
      if (session !== auth.sessionGeneration) throw new Error('STALE_SESSION')
      return result
    }

    return submitManualTicket(idempotencyKey, onReplay)
  }

  function captureManualTicket(): { payload: CreateManualTicketJsonPayload; photos: readonly File[] } {
    if (!lightingPointId.value) {
      throw new Error('LIGHTING_POINT_REQUIRED')
    }

    const basePayload = {
      lighting_point_id: lightingPointId.value,
      facility_asset_id: facilityAssetId.value ?? undefined,
      fault_type: faultType.value,
      title: title.value.trim() || `${FAULT_DEFAULT_TITLE[faultType.value]}工单`,
      description: description.value.trim() || undefined,
      safety_flag: safetyFlag.value,
      manual_note: manualNote.value.trim() || undefined,
    }

    if (hasAnalyzed.value && !draftTicket.value && evidences.value.length > 0) {
      const candidateDecisions = referenceCandidates.value
        .filter((item) => item.decision === 'modified' || item.decision === 'rejected')
        .map((item) => {
          if (item.decision === 'modified') {
            if (!item.editedFaultType) throw new Error('CANDIDATE_DECISIONS_INCOMPLETE')
            return { evidence_id: item.evidenceId, candidate_id: item.candidate.candidate_id, decision: 'modified' as const, fault_type: item.editedFaultType, manual_note: item.editedNote }
          }
          return { evidence_id: item.evidenceId, candidate_id: item.candidate.candidate_id, decision: 'rejected' as const }
        })
      return {
        payload: { ...basePayload, evidence_ids: evidences.value.map((ev) => ev.id), candidate_decisions: candidateDecisions },
        photos: [],
      }
    }

    if (files.value.length > 0) return { payload: basePayload, photos: [...files.value] }

    const evidenceIds = evidences.value.map((e) => e.id).filter((id) => typeof id === 'number')
    return {
      payload: { ...basePayload, evidence_ids: evidenceIds.length > 0 ? evidenceIds : undefined },
      photos: [],
    }
  }

  async function submitManualTicket(preferredKey?: string, onReplay?: () => void): Promise<FaultTicketOut> {
    if (manualSubmissionPending.value) throw new Error('SUBMIT_IN_PROGRESS')
    const { payload, photos } = captureManualTicket()
    const session = auth.sessionGeneration
    const revision = manualDraftRevision
    manualSubmissionPending.value = true
    lastConsumedManualTicketId.value = null

    let fingerprint: string | undefined
    try {
      // Multipart replay identity follows server-side filename, byte digest and size in upload order.
      const photoDigests = []
      for (const photo of photos) {
        const bytes = await photo.arrayBuffer()
        const digest = globalThis.crypto?.subtle
          ? new Uint8Array(await globalThis.crypto.subtle.digest('SHA-256', bytes))
          : sha256(new Uint8Array(bytes))
        photoDigests.push([photo.name || 'upload', Array.from(digest), photo.size])
      }
      fingerprint = JSON.stringify([payload, photoDigests])
      if (session !== auth.sessionGeneration) throw new Error('STALE_SESSION')

      let ticket = completedManualTickets.get(fingerprint)
      if (ticket) {
        onReplay?.()
      } else {
        const unusedPreferredKey = preferredKey && ![...pendingManualKeys.values()].includes(preferredKey)
          ? preferredKey : undefined
        const key = pendingManualKeys.get(fingerprint) ?? unusedPreferredKey ?? generateUuidV4()
        pendingManualKeys.set(fingerprint, key)
        ticket = photos.length > 0
          ? await createManualTicketMultipartApi({ ...payload, files: [...photos] }, key, onReplay)
          : await createManualTicketJsonApi(payload, key, onReplay)
      }
      if (session !== auth.sessionGeneration) throw new Error('STALE_SESSION')

      pendingManualKeys.delete(fingerprint)
      if (revision === manualDraftRevision) {
        completedManualTickets.delete(fingerprint)
        reset()
        lastConsumedManualTicketId.value = ticket.id
      } else {
        completedManualTickets.set(fingerprint, ticket)
      }
      return ticket
    } catch (error: unknown) {
      if (fingerprint !== undefined && session === auth.sessionGeneration && isApiError(error) &&
          ['IDEMPOTENCY_PAYLOAD_MISMATCH', 'IDEMPOTENCY_KEY_INVALID'].includes(error.error.code)) {
        pendingManualKeys.delete(fingerprint)
      }
      throw error
    } finally {
      if (session === auth.sessionGeneration) manualSubmissionPending.value = false
    }
  }

  // 草稿与候选绑定分析时的点位：更换点位必须显式作废分析产物
  // （保留已选图片与填报内容，便于直接重新分析或转人工报障）。
  function abandonAnalysisRecovery(): void {
    if (analyzeInProgress.value) throw new Error('ANALYSIS_IN_PROGRESS')
    clearAnalysisMarker()
    pendingAnalysis.value = null
  }

  function discardAnalysis(): void {
    if (pendingAnalysis.value || analysisRecoveryAfterRefresh.value) throw new Error('ANALYSIS_RESULT_UNKNOWN')
    analysisSequence++
    analyzeInProgress.value = false
    evidences.value = []
    draftTicket.value = null
    decisions.value = {}
    selectedMainFaultType.value = null
    hasAnalyzed.value = false
    visionFallback.value = null
  }

  function reset(): void {
    if (pendingAnalysis.value || analysisRecoveryAfterRefresh.value) throw new Error('ANALYSIS_RESULT_UNKNOWN')
    analysisSequence++
    analyzeInProgress.value = false
    files.value = []
    evidences.value = []
    draftTicket.value = null
    decisions.value = {}
    selectedMainFaultType.value = null
    manualMode.value = false
    faultType.value = 'LAMP_OUT'
    title.value = ''
    description.value = ''
    manualNote.value = ''
    safetyFlag.value = false
    photoError.value = null
    visionFallback.value = null
    hasAnalyzed.value = false
    showReferenceBoxes.value = true
  }

  return {
    lightingPointId,
    regionId,
    facilityAssetId,
    sceneLightingHint,
    files,
    evidences,
    draftTicket,
    decisions,
    manualMode,
    faultType,
    selectedMainFaultType,
    retainedFaultTypes,
    title,
    description,
    manualNote,
    safetyFlag,
    showReferenceBoxes,
    manualSubmissionPending,
    lastConsumedManualTicketId,
    photoError,
    visionFallback,
    analyzeInProgress,
    assetUpdatePending,
    pendingAnalysis,
    analysisRecoveryAfterRefresh,
    restoreAnalysisRecovery,
    abandonAnalysisRecovery,
    hasAnalyzed,
    flattenedCandidates,
    faultCandidates,
    referenceCandidates,
    hasBaselineMode,
    hasQualityFail,
    isAllReferenceOrEmpty,
    faultDisposedCount,
    allFaultCandidatesDisposed,
    allFaultCandidatesRejected,
    setFiles,
    removeFile,
    clearPhotoError,
    setPhotoError,
    analyze,
    resumeDraft,
    decideCandidate,
    submitConfirmedOrManual,
    discardAnalysis,
    reset,
  }
})

const FAULT_DEFAULT_TITLE: Record<FaultType, string> = {
  LAMP_OUT: '路灯灭灯故障',
  FIXTURE_DAMAGED: '灯具破损故障',
  OCCLUDED: '照明遮挡故障',
  ELECTRIC_HAZARD: '电气安全隐患',
  FLICKERING: '路灯闪烁故障',
  OTHER: '公共照明异常',
}
