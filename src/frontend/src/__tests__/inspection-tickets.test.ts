import { webcrypto } from 'node:crypto'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import type { AiCandidatesResponseOut, FaultEvidenceOut, FaultTicketDetailOut, FaultTicketOut } from '@/shared/types'

vi.mock('@/api/tickets', () => ({
  analyzeAiCandidatesApi: vi.fn(), confirmTicketApi: vi.fn(),
  createManualTicketJsonApi: vi.fn(), createManualTicketMultipartApi: vi.fn(),
  listTicketsApi: vi.fn(), getTicketDetailApi: vi.fn(), patchTicketApi: vi.fn(),
  cancelTicketApi: vi.fn(), regradeTicketApi: vi.fn(), uploadTicketEvidencesApi: vi.fn(),
}))
vi.mock('@/api/operations', () => ({ submitAcceptanceApi: vi.fn(), reviewResolveTicketApi: vi.fn() }))
vi.mock('@/api/dispatches', () => ({ dispatchTicketApi: vi.fn(), reassignTicketApi: vi.fn() }))
vi.mock('@/shared/api', () => ({
  apiClient: { get: vi.fn() },
  isApiError: (value: unknown) => typeof value === 'object' && value !== null && 'httpStatus' in value && 'error' in value,
}))

import * as api from '@/api/tickets'
import { useInspectionStore } from '@/stores/inspection'
import { useTicketsStore } from '@/stores/tickets'
import { useAuthStore } from '@/stores/auth'
import { apiClient } from '@/shared/api'

const ticket = (id = 1, title = 'draft') => ({ id, title, fault_type: 'LAMP_OUT', status: 'AI_CANDIDATE_PENDING', description: 'old', lighting_point_id: 12, region_id: 2, facility_asset_id: null } as FaultTicketOut)
const evidence = (id: number, candidates: object[]) => ({ id, analysis_id: `analysis-${id}`, ai_result_json: { analysis_id: `analysis-${id}`, candidates } } as unknown as FaultEvidenceOut)
const candidate = (candidate_id: string, is_fault_candidate: boolean, candidate_fault_type = 'LAMP_OUT') => ({ candidate_id, is_fault_candidate, candidate_fault_type })
const detail = (id: number, title: string) => ({ ...ticket(id, title), evidences: [] } as unknown as FaultTicketDetailOut)
function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason?: unknown) => void
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

beforeEach(() => {
  setActivePinia(createPinia())
  vi.resetAllMocks()
  sessionStorage.clear()
  vi.stubGlobal('crypto', webcrypto)
  const auth = useAuthStore()
  auth.token = 'token'
  auth.account = { id: 37 } as NonNullable<typeof auth.account>
  auth.meLoaded = true
  vi.mocked(apiClient.get).mockResolvedValue({ status: 200, data: { version: 1, epoch: '3e3520dc-50a8-4736-a6c6-0f987e283865', generation: '7' } })
})

afterEach(() => {
  vi.unstubAllGlobals()
  sessionStorage.clear()
})

describe('inspection store', () => {
  it('blocks confirming a draft if a modified candidate lacks its new fault type', async () => {
    const store = useInspectionStore()
    store.resumeDraft(ticket(), [evidence(10, [candidate('a', true), candidate('b', true, 'OTHER')])])
    store.decideCandidate(10, 'a', 'confirmed')
    store.decideCandidate(10, 'b', 'modified')
    store.selectedMainFaultType = 'LAMP_OUT'
    await expect(store.submitConfirmedOrManual('confirm')).rejects.toThrow('CANDIDATE_DECISIONS_INCOMPLETE')
    expect(api.confirmTicketApi).not.toHaveBeenCalled()
  })

  it('omits a cleared optional draft title when confirming decisions', async () => {
    const store = useInspectionStore()
    store.resumeDraft(ticket(), [evidence(10, [candidate('a', true)])])
    store.decideCandidate(10, 'a', 'confirmed')
    store.selectedMainFaultType = 'LAMP_OUT'
    store.title = '  '
    vi.mocked(api.confirmTicketApi).mockResolvedValue({ ...ticket(), status: 'PENDING_DISPATCH' })
    vi.mocked(api.getTicketDetailApi).mockResolvedValue(detail(1, 'fresh'))
    await store.submitConfirmedOrManual('confirm-key')
    expect(apiClient.get).toHaveBeenCalledExactlyOnceWith('/tickets/1/operation-fence', expect.objectContaining({ sessionGeneration: useAuthStore().sessionGeneration }))
    const call = vi.mocked(api.confirmTicketApi).mock.calls[0]
    expect(api.confirmTicketApi).toHaveBeenCalledTimes(1)
    expect(call.slice(0, 2)).toEqual([1, expect.objectContaining({ fault_type: 'LAMP_OUT', title: undefined, candidate_decisions: [{ evidence_id: 10, candidate_id: 'a', decision: 'confirmed' }] })])
    expect(call[2]).toEqual({
      headers: expect.objectContaining({ 'Idempotency-Key': expect.stringMatching(/^[a-f0-9]{64}$/) }),
      sessionGeneration: useAuthStore().sessionGeneration,
    })
    expect(api.getTicketDetailApi).toHaveBeenCalledExactlyOnceWith(1, { metaFlags: { skipGlobalErrorBanner: true } })
  })

  it.each(['UNSUPPORTED_IMAGE_FORMAT', 'MEDIA_VIDEO_STREAM_FORBIDDEN', 'IMAGE_SIZE_EXCEEDED', 'IMAGE_PIXEL_LIMIT_EXCEEDED', 'TOO_MANY_FILES', 'NO_FILES'])('reports upload error %s when the server omits its message', async code => {
    const store = useInspectionStore()
    const failure = { httpStatus: 400, error: { code, message: '' } }
    vi.mocked(api.analyzeAiCandidatesApi).mockRejectedValueOnce(failure)
    await expect(store.analyze('analysis')).rejects.toBe(failure)
    expect(store.photoError).toEqual({ code, message: code })
    expect(store.manualMode).toBe(false)
    expect(store.analyzeInProgress).toBe(false)
  })

  it('propagates an unexpected analysis error without inventing a fallback', async () => {
    const store = useInspectionStore()
    const failure = new Error('local failure')
    vi.mocked(api.analyzeAiCandidatesApi).mockRejectedValueOnce(failure)
    await expect(store.analyze('analysis')).rejects.toBe(failure)
    expect(store.photoError).toBeNull()
    expect(store.visionFallback).toBeNull()
    expect(store.analyzeInProgress).toBe(false)
  })

  it('reads top-level analysis metadata while tolerating evidence without candidates', async () => {
    const store = useInspectionStore()
    const response = { ticket: null, evidences: [
      { id: 7, analysis_id: 'run-7', ai_result_json: null, candidates: [candidate('ref', false)], inference_mode: 'baseline_pretrained_opencv', image_quality: { quality_grade: 'fail' }, primary_fault_type_suggestion: 'FIXTURE_DAMAGED' },
      { id: 8, analysis_id: null, ai_result_json: null },
    ] } as unknown as AiCandidatesResponseOut
    vi.mocked(api.analyzeAiCandidatesApi).mockResolvedValue(response)
    await store.analyze('analysis')
    expect(store.flattenedCandidates.map(item => [item.evidenceId, item.analysisId, item.decision])).toEqual([[7, 'run-7', 'pending']])
    expect(store.hasBaselineMode).toBe(true)
    expect(store.hasQualityFail).toBe(true)
    expect(store.faultType).toBe('FIXTURE_DAMAGED')
    expect(store.draftTicket).toBeNull()
    expect(api.createManualTicketJsonApi).not.toHaveBeenCalled()
  })

  it('restores a draft evidence identifier when the analysis ID is absent', () => {
    const store = useInspectionStore()
    const entry = { ...evidence(10, [candidate('a', true)]), analysis_id: null }
    store.resumeDraft(ticket(), [entry])
    expect(store.evidences[0].analysis_id).toBe('10')
    expect(store.flattenedCandidates.map(item => item.candidate.candidate_id)).toEqual(['a'])
    expect(store.lightingPointId).toBe(12)
  })

  it('rejects a manual reference reclassification with no replacement fault type', async () => {
    const store = useInspectionStore()
    store.lightingPointId = 12
    vi.mocked(api.analyzeAiCandidatesApi).mockResolvedValue({ ticket: null, evidences: [evidence(7, [candidate('ref', false)])] } as unknown as AiCandidatesResponseOut)
    await store.analyze('analysis')
    store.decideCandidate(7, 'ref', 'modified')
    await expect(store.submitConfirmedOrManual('manual')).rejects.toThrow('CANDIDATE_DECISIONS_INCOMPLETE')
    expect(api.createManualTicketJsonApi).not.toHaveBeenCalled()
    expect(api.createManualTicketMultipartApi).not.toHaveBeenCalled()
  })

  it('blocks manual reporting without a point, then sends selected photos through multipart', async () => {
    const store = useInspectionStore()
    store.manualMode = true
    const photo = new File(['photo'], 'site.png', { type: 'image/png' })
    store.files = [photo]
    await expect(store.submitConfirmedOrManual('manual-key')).rejects.toThrow('LIGHTING_POINT_REQUIRED')
    expect(api.createManualTicketMultipartApi).not.toHaveBeenCalled()
    store.lightingPointId = 12
    store.description = '  现场线路损坏  '
    store.safetyFlag = true
    vi.mocked(api.createManualTicketMultipartApi).mockResolvedValue(ticket())
    await store.submitConfirmedOrManual('manual-key')
    expect(api.createManualTicketMultipartApi).toHaveBeenCalledExactlyOnceWith({
      lighting_point_id: 12, facility_asset_id: undefined, fault_type: 'LAMP_OUT', title: '路灯灭灯故障工单', description: '现场线路损坏', safety_flag: true, manual_note: undefined, files: [photo],
    }, 'manual-key', undefined)
    expect(api.createManualTicketJsonApi).not.toHaveBeenCalled()
  })

  it('reuses manual multipart keys for the same ordered file content and changes them for a different upload', async () => {
    const store = useInspectionStore()
    store.manualMode = true
    store.lightingPointId = 12
    const photo = (contents: string) => new File([contents], 'site.png', { type: 'image/png' })
    const firstPhoto = photo('abc')
    const secondPhoto = photo('xyz')
    store.files = [firstPhoto, secondPhoto]
    const request = vi.mocked(api.createManualTicketMultipartApi)
    request.mockRejectedValue(new Error('response lost'))

    const first = store.submitConfirmedOrManual()
    store.files.reverse()
    await expect(first).rejects.toThrow('response lost')
    expect(request.mock.calls[0][0].files[0]).toBe(firstPhoto)
    expect(request.mock.calls[0][0].files[1]).toBe(secondPhoto)
    const originalKey = request.mock.calls[0][1]
    expect(originalKey).toEqual(expect.stringMatching(/^[A-Za-z0-9_-]{8,128}$/))

    await expect(store.submitConfirmedOrManual()).rejects.toThrow('response lost')
    const reorderedKey = request.mock.calls[1][1]
    expect(reorderedKey).not.toBe(originalKey)
    store.files = [photo('abc'), photo('uvw')]
    await expect(store.submitConfirmedOrManual()).rejects.toThrow('response lost')
    expect(request.mock.calls[2][1]).not.toBe(originalKey)
    expect(request.mock.calls[2][1]).not.toBe(reorderedKey)

    store.files = [photo('abc'), photo('xyz')]
    request.mockResolvedValueOnce({ ...ticket(9), status: 'PENDING_DISPATCH' })
    await expect(store.submitConfirmedOrManual()).resolves.toMatchObject({ id: 9 })
    expect(request.mock.calls[3][1]).toBe(originalKey)
    expect(store.files).toEqual([])
    expect(store.manualMode).toBe(false)
    expect(store.lastConsumedManualTicketId).toBe(9)
  })

  it('retains a newer draft when an older manual submission succeeds', async () => {
    const store = useInspectionStore()
    const request = vi.mocked(api.createManualTicketJsonApi)
    const reply = deferred<FaultTicketOut>()
    request.mockReturnValueOnce(reply.promise)
    store.manualMode = true
    store.lightingPointId = 12
    store.description = '旧草稿'
    const original = store.submitConfirmedOrManual()
    store.description = '新草稿'
    reply.resolve({ ...ticket(9), status: 'PENDING_DISPATCH' })
    await original
    expect(store.description).toBe('新草稿')

    store.description = '旧草稿'
    await expect(store.submitConfirmedOrManual()).resolves.toMatchObject({ id: 9 })
    expect(request).toHaveBeenCalledOnce()
    expect(store.description).toBe('')
  })

  it('drops the ambiguous manual key on a session change', async () => {
    const store = useInspectionStore()
    const request = vi.mocked(api.createManualTicketJsonApi)
    request.mockRejectedValue(new Error('response lost'))
    store.manualMode = true
    store.lightingPointId = 12
    await expect(store.submitConfirmedOrManual()).rejects.toThrow('response lost')
    useAuthStore().clearSession()
    store.manualMode = true
    store.lightingPointId = 12
    await expect(store.submitConfirmedOrManual()).rejects.toThrow('response lost')
    expect(request.mock.calls[1][0]).toEqual(request.mock.calls[0][0])
    expect(request.mock.calls[1][1]).not.toBe(request.mock.calls[0][1])
  })

  it('requires disposed faults and a retained main type, then sends exact decisions', async () => {
    const store = useInspectionStore()
    store.resumeDraft(ticket(), [evidence(10, [candidate('a', true), candidate('b', true, 'OTHER'), candidate('ref', false)])])
    expect(store.flattenedCandidates.map(x => [x.evidenceId, x.analysisId, x.decision])).toEqual([[10, 'analysis-10', 'pending'], [10, 'analysis-10', 'pending'], [10, 'analysis-10', 'pending']])
    store.decideCandidate(10, 'a', 'confirmed')
    store.selectedMainFaultType = 'LAMP_OUT'
    await expect(store.submitConfirmedOrManual('key')).rejects.toThrow('CANDIDATE_DECISIONS_INCOMPLETE')
    store.decideCandidate(10, 'b', 'modified', 'FIXTURE_DAMAGED', 'changed')
    expect(store.selectedMainFaultType).toBeNull()
    expect(store.retainedFaultTypes).toEqual(['LAMP_OUT', 'FIXTURE_DAMAGED'])
    store.selectedMainFaultType = 'OTHER'
    await expect(store.submitConfirmedOrManual('key')).rejects.toThrow('CANDIDATE_DECISIONS_INCOMPLETE')
    store.decideCandidate(10, 'ref', 'rejected')
    store.selectedMainFaultType = 'FIXTURE_DAMAGED'
    store.manualNote = ' note '
    store.title = ' title '
    const pending = deferred<FaultTicketOut>()
    vi.mocked(api.confirmTicketApi).mockReturnValue(pending.promise)
    vi.mocked(api.getTicketDetailApi).mockResolvedValue(detail(1, 'fresh'))
    const replay = vi.fn()
    const submission = store.submitConfirmedOrManual('confirm-key', replay)
    await vi.waitFor(() => expect(api.confirmTicketApi).toHaveBeenCalledTimes(1))
    const call = vi.mocked(api.confirmTicketApi).mock.calls[0]
    expect(call.slice(0, 2)).toEqual([1, {
      candidate_decisions: [
        { evidence_id: 10, candidate_id: 'a', decision: 'confirmed' },
        { evidence_id: 10, candidate_id: 'b', decision: 'modified', fault_type: 'FIXTURE_DAMAGED', manual_note: 'changed' },
        { evidence_id: 10, candidate_id: 'ref', decision: 'rejected' },
      ], fault_type: 'FIXTURE_DAMAGED', safety_flag: false, manual_note: 'note', title: 'title', description: 'old',
    }])
    call[3]?.()
    expect(replay).toHaveBeenCalledTimes(1)
    pending.resolve({ ...ticket(), status: 'PENDING_DISPATCH' })
    await submission
    expect(api.getTicketDetailApi).toHaveBeenCalledExactlyOnceWith(1, { metaFlags: { skipGlobalErrorBanner: true } })
  })

  it('ignores replay callbacks from an invalidated session', async () => {
    const store = useInspectionStore()
    const auth = useAuthStore()
    const tickets = useTicketsStore()
    store.resumeDraft(ticket(), [evidence(10, [candidate('a', true)])])
    store.decideCandidate(10, 'a', 'confirmed')
    store.selectedMainFaultType = 'LAMP_OUT'
    const pending = deferred<FaultTicketOut>()
    vi.mocked(api.confirmTicketApi).mockReturnValue(pending.promise)
    const replay = vi.fn()
    const submission = store.submitConfirmedOrManual('confirm-key', replay)
    await vi.waitFor(() => expect(api.confirmTicketApi).toHaveBeenCalledTimes(1))
    const callback = vi.mocked(api.confirmTicketApi).mock.calls[0][3]
    auth.sessionGeneration++
    callback?.()
    expect(replay).not.toHaveBeenCalled()
    pending.resolve({ ...ticket(), status: 'PENDING_DISPATCH' })
    await expect(submission).rejects.toThrow('STALE_SESSION')
    expect(tickets.detail).toBeNull()
    expect(tickets.writeRevision).toBe(0)
    expect(api.getTicketDetailApi).not.toHaveBeenCalled()
  })

  it('handles vision fallback and photo errors while rethrowing', async () => {
    const store = useInspectionStore()
    const vision = { httpStatus: 503, error: { code: 'VISION_TIMEOUT', message: '' } }
    vi.mocked(api.analyzeAiCandidatesApi).mockRejectedValueOnce(vision)
    await expect(store.analyze('v')).rejects.toBe(vision)
    expect(store.manualMode).toBe(true)
    expect(store.visionFallback).toEqual({ code: 'VISION_TIMEOUT', message: '智能识别当前不可用，请切换手动填报' })
    expect(store.analyzeInProgress).toBe(false)
    const photo = { httpStatus: 400, error: { code: 'NO_FILES', message: 'missing' } }
    vi.mocked(api.analyzeAiCandidatesApi).mockRejectedValueOnce(photo)
    await expect(store.analyze('p')).rejects.toBe(photo)
    expect(store.visionFallback).toBeNull()
    expect(store.photoError).toEqual({ code: 'NO_FILES', message: 'missing' })
  })

  it('reuses analyzed reference evidence in manual JSON with explicit decisions', async () => {
    const store = useInspectionStore()
    store.lightingPointId = 12
    const response = { ticket: null, evidences: [evidence(7, [candidate('ref', false), candidate('skip', false)])] } as unknown as AiCandidatesResponseOut
    vi.mocked(api.analyzeAiCandidatesApi).mockResolvedValue(response)
    await store.analyze('analysis')
    expect(store.isAllReferenceOrEmpty).toBe(true)
    store.decideCandidate(7, 'ref', 'modified', 'OTHER', 'manual')
    vi.mocked(api.createManualTicketJsonApi).mockResolvedValue(ticket())
    await store.submitConfirmedOrManual('manual')
    expect(api.createManualTicketJsonApi).toHaveBeenCalledExactlyOnceWith({
      lighting_point_id: 12, facility_asset_id: undefined, fault_type: 'LAMP_OUT', title: '路灯灭灯故障工单', description: undefined, safety_flag: false, manual_note: undefined,
      evidence_ids: [7], candidate_decisions: [{ evidence_id: 7, candidate_id: 'ref', decision: 'modified', fault_type: 'OTHER', manual_note: 'manual' }],
    }, 'manual', undefined)
    expect(api.createManualTicketMultipartApi).not.toHaveBeenCalled()
  })
})

describe('tickets store', () => {
  it('locks writes during refresh failure and unlocks only after successful detail refresh', async () => {
    const store = useTicketsStore()
    vi.mocked(api.getTicketDetailApi).mockResolvedValueOnce(detail(1, 'before')).mockRejectedValueOnce(new Error('offline')).mockResolvedValueOnce(detail(1, 'fresh'))
    await store.fetchDetail(1)
    vi.mocked(api.patchTicketApi).mockResolvedValue(ticket(1, 'written'))
    await expect(store.updateDraft(1, { title: 'written' })).resolves.toEqual(ticket(1, 'written'))
    expect(store.detail?.title).toBe('written')
    expect(store.staleTicketIds).toEqual([1])
    expect(store.writingTicketIds).toEqual([])
    expect(store.writeRevision).toBe(1)
    await expect(store.updateDraft(1, { title: 'again' })).rejects.toThrow('TICKET_REFRESH_REQUIRED')
    expect(api.patchTicketApi).toHaveBeenCalledTimes(1)
    await store.fetchDetail(1)
    expect(store.detail?.title).toBe('fresh')
    expect(store.staleTicketIds).toEqual([])
  })

  it('rejects older detail responses and preserves the latest ticket', async () => {
    const store = useTicketsStore()
    const first = deferred<FaultTicketDetailOut>()
    const second = deferred<FaultTicketDetailOut>()
    vi.mocked(api.getTicketDetailApi).mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)
    const older = store.fetchDetail(1)
    const newer = store.fetchDetail(2)
    second.resolve(detail(2, 'new'))
    await newer
    first.resolve(detail(1, 'old'))
    await expect(older).rejects.toThrow('STALE_TICKET_RESPONSE')
    expect(store.detail?.id).toBe(2)
    expect(store.loadingDetail).toBe(false)
  })

  it('discards an old session list response without changing current loading state', async () => {
    const store = useTicketsStore()
    const auth = useAuthStore()
    const oldList = deferred<Awaited<ReturnType<typeof api.listTicketsApi>>>()
    const newList = deferred<Awaited<ReturnType<typeof api.listTicketsApi>>>()
    vi.mocked(api.listTicketsApi).mockReturnValueOnce(oldList.promise).mockReturnValueOnce(newList.promise)
    const old = store.fetchList({ page: 2 })
    auth.sessionGeneration++
    const current = store.fetchList({ page: 3 })
    oldList.resolve({ items: [ticket(1, 'old')], total: 1, page: 2, page_size: 20 })
    await old
    expect(store.list).toEqual([])
    expect(store.total).toBe(0)
    expect(store.loadingList).toBe(true)
    newList.resolve({ items: [ticket(2, 'new')], total: 1, page: 3, page_size: 20 })
    await current
    expect(store.list.map(item => item.id)).toEqual([2])
    expect(store.total).toBe(1)
    expect(store.loadingList).toBe(false)
    expect(api.listTicketsApi).toHaveBeenNthCalledWith(2, { page: 3, page_size: 20 })
  })

  it('invalidates old session writes without releasing a new session write', async () => {
    const store = useTicketsStore()
    const auth = useAuthStore()
    const oldWrite = deferred<FaultTicketOut>()
    const newWrite = deferred<FaultTicketOut>()
    vi.mocked(api.patchTicketApi).mockReturnValueOnce(oldWrite.promise).mockReturnValueOnce(newWrite.promise)
    const old = store.updateDraft(1, { title: 'old' })
    expect(store.writingTicketIds).toEqual([1])
    auth.sessionGeneration++
    expect(store.writingTicketIds).toEqual([])
    const current = store.updateDraft(1, { title: 'new' })
    oldWrite.resolve(ticket(1, 'old'))
    await expect(old).rejects.toThrow('STALE_SESSION')
    expect(store.writingTicketIds).toEqual([1])
    await expect(store.updateDraft(1, { title: 'blocked' })).rejects.toThrow('TICKET_REFRESH_REQUIRED')
    vi.mocked(api.getTicketDetailApi).mockResolvedValue(detail(1, 'new fresh'))
    newWrite.resolve(ticket(1, 'new'))
    await current
    expect(store.detail?.title).toBe('new fresh')
    expect(store.writingTicketIds).toEqual([])
    expect(store.writeRevision).toBe(1)
  })
})
