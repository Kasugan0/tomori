import { webcrypto } from 'node:crypto'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import type { FaultEvidenceOut, FaultTicketDetailOut, FaultTicketOut } from '@/shared/types'
import type { ConfirmTicketPayload } from '@/api/tickets'

vi.mock('@/api/tickets', () => ({
  analyzeAiCandidatesApi: vi.fn(), confirmTicketApi: vi.fn(),
  createManualTicketJsonApi: vi.fn(), createManualTicketMultipartApi: vi.fn(),
  listTicketsApi: vi.fn(), getTicketDetailApi: vi.fn(), patchTicketApi: vi.fn(),
  cancelTicketApi: vi.fn(), regradeTicketApi: vi.fn(), uploadTicketEvidencesApi: vi.fn(),
}))
vi.mock('@/api/operations', () => ({ submitAcceptanceApi: vi.fn(), reviewResolveTicketApi: vi.fn() }))
vi.mock('@/api/dispatches', () => ({ dispatchTicketApi: vi.fn(), reassignTicketApi: vi.fn() }))
vi.mock('@/api/auth', () => ({ loginApi: vi.fn(), logoutApi: vi.fn(), fetchMeApi: vi.fn() }))
vi.mock('@/shared/api', () => ({
  apiClient: { get: vi.fn() },
  isApiError: (value: unknown) => typeof value === 'object' && value !== null && 'httpStatus' in value && 'error' in value,
}))

import * as api from '@/api/tickets'
import { apiClient } from '@/shared/api'
import { useAuthStore } from '@/stores/auth'
import { useInspectionStore } from '@/stores/inspection'
import { useTicketsStore } from '@/stores/tickets'

const ticket = (title = 'draft', status: FaultTicketOut['status'] = 'AI_CANDIDATE_PENDING') => ({ id: 1, title, status, fault_type: 'LAMP_OUT', description: 'old', lighting_point_id: 12, region_id: 2, facility_asset_id: null } as FaultTicketOut)
const evidence = { id: 10, analysis_id: 'analysis-10', ai_result_json: { analysis_id: 'analysis-10', candidates: [
  { candidate_id: 'a', is_fault_candidate: true, candidate_fault_type: 'LAMP_OUT' },
] } } as unknown as FaultEvidenceOut
const detail = (title: string) => ({ ...ticket(title, 'PENDING_DISPATCH'), evidences: [] } as unknown as FaultTicketDetailOut)
const epoch = '3e3520dc-50a8-4736-a6c6-0f987e283865'
const manualCreationKey = '11111111-1111-4111-8111-111111111111'

function authenticate(id: number) {
  const auth = useAuthStore()
  auth.token = `token-${id}`
  auth.account = { id } as NonNullable<typeof auth.account>
  auth.meLoaded = true
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((done) => { resolve = done })
  return { promise, resolve }
}

function prepareDraft() {
  const inspection = useInspectionStore()
  inspection.resumeDraft(ticket(), [evidence])
  inspection.decideCandidate(10, 'a', 'confirmed')
  inspection.selectedMainFaultType = 'LAMP_OUT'
  return inspection
}

beforeEach(() => {
  setActivePinia(createPinia())
  vi.resetAllMocks()
  sessionStorage.clear()
  vi.stubGlobal('crypto', webcrypto)
  authenticate(37)
  vi.mocked(apiClient.get).mockResolvedValue({ status: 200, data: { version: 1, epoch, generation: '7' } })
})

afterEach(() => {
  vi.unstubAllGlobals()
  sessionStorage.clear()
})

describe('inspection confirmation intent', () => {
  it('replays the committed request after a lost response despite changed candidate decisions', async () => {
    const inspection = prepareDraft()
    const tickets = useTicketsStore()
    const lost = new Error('response lost after commit')
    const committed = ticket('confirmed', 'PENDING_DISPATCH')
    let committedRequest: { id: number; payload: ConfirmTicketPayload; config: Parameters<typeof api.confirmTicketApi>[2] } | undefined
    vi.mocked(api.confirmTicketApi).mockImplementation(async (id, payload, config, onReplay) => {
      if (!committedRequest) {
        committedRequest = { id, payload: structuredClone(payload), config }
        throw lost
      }
      expect({ id, payload, config }).toEqual(committedRequest)
      onReplay?.()
      return committed
    })
    vi.mocked(api.getTicketDetailApi).mockResolvedValue(detail('confirmed'))

    await expect(inspection.submitConfirmedOrManual(manualCreationKey)).rejects.toBe(lost)
    const config = vi.mocked(api.confirmTicketApi).mock.calls[0][2]
    const key = config.headers?.['Idempotency-Key']
    expect(key).toMatch(/^[a-f0-9]{64}$/)
    expect(config).toMatchObject({ sessionGeneration: useAuthStore().sessionGeneration })
    expect(tickets.ticketIntents[1]).toMatchObject({ kind: 'confirm', phase: 'unknown', key })
    const originalPayload: ConfirmTicketPayload = {
      candidate_decisions: [{ evidence_id: 10, candidate_id: 'a', decision: 'confirmed' }],
      fault_type: 'LAMP_OUT', safety_flag: false, manual_note: undefined, title: 'draft', description: 'old',
    }
    expect(api.confirmTicketApi).toHaveBeenCalledWith(1, originalPayload, config, expect.any(Function))

    inspection.decideCandidate(10, 'a', 'modified', 'FIXTURE_DAMAGED', 'changed')
    inspection.selectedMainFaultType = 'FIXTURE_DAMAGED'
    inspection.title = 'changed'
    await tickets.fetchDetail(1)
    await expect(tickets.confirm(1, { ...originalPayload, title: 'other' })).rejects.toThrow('TICKET_INTENT_PENDING')
    expect(api.confirmTicketApi).toHaveBeenCalledTimes(1)
    expect(tickets.ticketIntents[1]?.phase).toBe('unknown')

    const replay = vi.fn()
    await expect(inspection.submitConfirmedOrManual(manualCreationKey, replay)).resolves.toEqual(committed)
    expect(api.confirmTicketApi).toHaveBeenCalledTimes(2)
    expect(api.confirmTicketApi).toHaveBeenNthCalledWith(2, 1, originalPayload, config, expect.any(Function))
    expect(apiClient.get).toHaveBeenCalledExactlyOnceWith('/tickets/1/operation-fence', expect.objectContaining({ sessionGeneration: useAuthStore().sessionGeneration }))
    expect(replay).toHaveBeenCalledOnce()
    expect(tickets.ticketIntents[1]).toBeUndefined()
  })

  it('replays an intent started through tickets after the inspection draft changes', async () => {
    const inspection = prepareDraft()
    const tickets = useTicketsStore()
    const payload: ConfirmTicketPayload = {
      candidate_decisions: [{ evidence_id: 10, candidate_id: 'a', decision: 'confirmed' }],
      fault_type: 'LAMP_OUT', safety_flag: false, title: 'original', description: 'old',
    }
    const lost = new Error('response lost after commit')
    vi.mocked(api.confirmTicketApi).mockRejectedValueOnce(lost).mockResolvedValueOnce(ticket('confirmed', 'PENDING_DISPATCH'))
    vi.mocked(api.getTicketDetailApi).mockResolvedValue(detail('confirmed'))
    await expect(tickets.confirm(1, payload)).rejects.toBe(lost)
    const config = vi.mocked(api.confirmTicketApi).mock.calls[0][2]
    payload.candidate_decisions[0].decision = 'rejected'
    inspection.decideCandidate(10, 'a', 'modified', 'FIXTURE_DAMAGED')
    inspection.selectedMainFaultType = 'FIXTURE_DAMAGED'
    inspection.manualMode = true
    await expect(inspection.submitConfirmedOrManual(manualCreationKey)).rejects.toThrow('TICKET_INTENT_PENDING')
    expect(api.createManualTicketJsonApi).not.toHaveBeenCalled()
    expect(api.createManualTicketMultipartApi).not.toHaveBeenCalled()
    expect(api.confirmTicketApi).toHaveBeenCalledTimes(1)
    inspection.manualMode = false
    await expect(inspection.submitConfirmedOrManual(manualCreationKey)).resolves.toEqual(ticket('confirmed', 'PENDING_DISPATCH'))
    expect(api.confirmTicketApi).toHaveBeenCalledTimes(2)
    expect(api.confirmTicketApi).toHaveBeenNthCalledWith(2, 1, {
      ...payload, candidate_decisions: [{ evidence_id: 10, candidate_id: 'a', decision: 'confirmed' }],
    }, config, expect.any(Function))
  })

  it('allows a corrected confirmation after a definitive rejection', async () => {
    const inspection = prepareDraft()
    const tickets = useTicketsStore()
    const rejection = { httpStatus: 422, standardResponse: true, error: { code: 'VALIDATION_ERROR', message: 'invalid' } }
    vi.mocked(api.confirmTicketApi).mockRejectedValueOnce(rejection).mockResolvedValueOnce(ticket('corrected', 'PENDING_DISPATCH'))
    vi.mocked(api.getTicketDetailApi).mockResolvedValue(detail('corrected'))
    await expect(inspection.submitConfirmedOrManual(manualCreationKey)).rejects.toBe(rejection)
    expect(tickets.ticketIntents[1]).toBeUndefined()
    inspection.decideCandidate(10, 'a', 'modified', 'FIXTURE_DAMAGED', 'corrected')
    inspection.selectedMainFaultType = 'FIXTURE_DAMAGED'
    await expect(inspection.submitConfirmedOrManual(manualCreationKey)).resolves.toEqual(ticket('corrected', 'PENDING_DISPATCH'))
    expect(api.confirmTicketApi).toHaveBeenNthCalledWith(2, 1, expect.objectContaining({
      candidate_decisions: [{ evidence_id: 10, candidate_id: 'a', decision: 'modified', fault_type: 'FIXTURE_DAMAGED', manual_note: 'corrected' }],
      fault_type: 'FIXTURE_DAMAGED',
    }), expect.objectContaining({ sessionGeneration: useAuthStore().sessionGeneration }), expect.any(Function))
    const [first, corrected] = vi.mocked(api.confirmTicketApi).mock.calls
    expect(corrected[2].headers?.['Idempotency-Key']).toMatch(/^[a-f0-9]{64}$/)
    expect(corrected[2].headers?.['Idempotency-Key']).not.toBe(first[2].headers?.['Idempotency-Key'])
  })

  it('keeps a new session intent and draft isolated from the old response', async () => {
    const inspection = prepareDraft()
    const tickets = useTicketsStore()
    const auth = useAuthStore()
    const oldResponse = deferred<FaultTicketOut>()
    const newResponse = deferred<FaultTicketOut>()
    vi.mocked(api.confirmTicketApi).mockReturnValueOnce(oldResponse.promise).mockReturnValueOnce(newResponse.promise)
    vi.mocked(api.getTicketDetailApi).mockResolvedValue(detail('new confirmed'))

    const old = inspection.submitConfirmedOrManual(manualCreationKey)
    await expect(inspection.submitConfirmedOrManual(manualCreationKey)).rejects.toThrow('TICKET_INTENT_PENDING')
    await vi.waitFor(() => expect(api.confirmTicketApi).toHaveBeenCalledTimes(1))
    auth.clearSession()
    expect(tickets.ticketIntents[1]).toBeUndefined()
    expect(inspection.draftTicket).toBeNull()
    authenticate(82)
    prepareDraft()
    inspection.title = 'new draft'
    const current = inspection.submitConfirmedOrManual(manualCreationKey)
    await vi.waitFor(() => expect(api.confirmTicketApi).toHaveBeenCalledTimes(2))
    const [first, second] = vi.mocked(api.confirmTicketApi).mock.calls
    const key = second[2].headers?.['Idempotency-Key']
    expect(key).toMatch(/^[a-f0-9]{64}$/)
    expect(key).not.toBe(first[2].headers?.['Idempotency-Key'])
    expect(second[2].sessionGeneration).toBe(auth.sessionGeneration)
    expect(first[2].sessionGeneration).not.toBe(auth.sessionGeneration)
    oldResponse.resolve(ticket('old confirmed', 'PENDING_DISPATCH'))
    await expect(old).rejects.toThrow('STALE_SESSION')
    expect(tickets.ticketIntents[1]).toMatchObject({ kind: 'confirm', phase: 'inFlight', key })
    expect(inspection.title).toBe('new draft')
    expect(tickets.writeRevision).toBe(0)
    newResponse.resolve(ticket('new confirmed', 'PENDING_DISPATCH'))
    await expect(current).resolves.toEqual(ticket('new confirmed', 'PENDING_DISPATCH'))
    expect(tickets.ticketIntents[1]).toBeUndefined()
    expect(tickets.detail?.title).toBe('new confirmed')
  })
})
