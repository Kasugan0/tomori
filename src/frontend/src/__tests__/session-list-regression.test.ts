import { webcrypto } from 'node:crypto'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import type { AiCandidatesResponseOut, FaultEvidenceOut, FaultTicketOut } from '@/shared/types'

vi.mock('@/api/tickets', () => ({
  analyzeAiCandidatesApi: vi.fn(), confirmTicketApi: vi.fn(), createManualTicketJsonApi: vi.fn(),
  createManualTicketMultipartApi: vi.fn(), listTicketsApi: vi.fn(), getTicketDetailApi: vi.fn(),
  patchTicketApi: vi.fn(), cancelTicketApi: vi.fn(), regradeTicketApi: vi.fn(), uploadTicketEvidencesApi: vi.fn(),
}))
vi.mock('@/api/operations', () => ({ submitAcceptanceApi: vi.fn(), reviewResolveTicketApi: vi.fn() }))
vi.mock('@/api/dispatches', () => ({ listDispatchesApi: vi.fn(), acceptDispatchApi: vi.fn(), rejectDispatchApi: vi.fn(), escalateDispatchApi: vi.fn(), completeDispatchApi: vi.fn(), dispatchTicketApi: vi.fn(), reassignTicketApi: vi.fn() }))
vi.mock('@/api/admin', () => ({ listRegionsApi: vi.fn(), listLightingPointsApi: vi.fn(), listFacilityAssetsApi: vi.fn() }))
vi.mock('@/api/auth', () => ({ listAccountsApi: vi.fn(), loginApi: vi.fn(), logoutApi: vi.fn(), fetchMeApi: vi.fn() }))
vi.mock('@/shared/api', () => ({ apiClient: { get: vi.fn() }, isApiError: () => false }))

import * as ticketsApi from '@/api/tickets'
import * as dispatchApi from '@/api/dispatches'
import * as adminApi from '@/api/admin'
import { useAuthStore } from '@/stores/auth'
import { apiClient } from '@/shared/api'
import { useInspectionStore } from '@/stores/inspection'
import { useDispatchesStore } from '@/stores/dispatches'
import { useMetadataStore } from '@/stores/metadata'
import { useTicketsStore } from '@/stores/tickets'

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(yes => { resolve = yes })
  return { promise, resolve }
}
const ticket = (id: number) => ({ id, title: 'draft', fault_type: 'LAMP_OUT', status: 'AI_CANDIDATE_PENDING', description: 'old', lighting_point_id: 12, region_id: 2, facility_asset_id: null } as FaultTicketOut)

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

it('keeps the latest list and its loading state when requests finish out of order', async () => {
  const store = useTicketsStore()
  const first = deferred<Awaited<ReturnType<typeof ticketsApi.listTicketsApi>>>()
  const second = deferred<Awaited<ReturnType<typeof ticketsApi.listTicketsApi>>>()
  vi.mocked(ticketsApi.listTicketsApi).mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)
  const old = store.fetchList({ page: 1 })
  const current = store.fetchList({ page: 2 })
  first.resolve({ items: [ticket(1)], total: 1, page: 1, page_size: 20 })
  await old
  expect(store.loadingList).toBe(true)
  expect(store.list).toEqual([])
  second.resolve({ items: [ticket(2)], total: 1, page: 2, page_size: 20 })
  await current
  expect(store.list.map(item => item.id)).toEqual([2])
  expect(store.loadingList).toBe(false)
})

it('clears session caches and rejects late responses', async () => {
  const auth = useAuthStore()
  const inspection = useInspectionStore()
  const dispatches = useDispatchesStore()
  const metadata = useMetadataStore()
  const analysis = deferred<AiCandidatesResponseOut>()
  const regions = deferred<Awaited<ReturnType<typeof adminApi.listRegionsApi>>>()
  const dispatch = deferred<Awaited<ReturnType<typeof dispatchApi.acceptDispatchApi>>>()
  vi.mocked(ticketsApi.analyzeAiCandidatesApi).mockReturnValue(analysis.promise)
  vi.mocked(adminApi.listRegionsApi).mockReturnValue(regions.promise)
  vi.mocked(dispatchApi.acceptDispatchApi).mockReturnValue(dispatch.promise)
  inspection.lightingPointId = 12
  inspection.description = 'private'
  dispatches.myDispatches = [{ id: 9 } as (typeof dispatches.myDispatches)[number]]
  dispatches.total = 1
  metadata.regions = [{ id: 9 } as (typeof metadata.regions)[number]]
  metadata.points = [{ id: 9 } as (typeof metadata.points)[number]]
  metadata.assets = [{ id: 9 } as (typeof metadata.assets)[number]]
  metadata.accounts = [{ id: 9 } as (typeof metadata.accounts)[number]]
  const oldAnalysis = inspection.analyze('key')
  const oldRegions = metadata.loadRegions()
  const oldDispatch = dispatches.accept(1, 'key')
  auth.sessionGeneration++
  expect(inspection.lightingPointId).toBeNull()
  expect(inspection.description).toBe('')
  expect(inspection.analyzeInProgress).toBe(false)
  expect(dispatches.myDispatches).toEqual([])
  expect(dispatches.total).toBe(0)
  expect(metadata.regions).toEqual([])
  expect(metadata.points).toEqual([])
  expect(metadata.assets).toEqual([])
  expect(metadata.accounts).toEqual([])
  analysis.resolve({ ticket: ticket(1), evidences: [] })
  regions.resolve([{ id: 1 }] as Awaited<ReturnType<typeof adminApi.listRegionsApi>>)
  dispatch.resolve({ id: 1 } as Awaited<ReturnType<typeof dispatchApi.acceptDispatchApi>>)
  await expect(oldAnalysis).rejects.toThrow('STALE_ANALYSIS')
  await expect(oldRegions).rejects.toThrow('STALE_SESSION')
  await expect(oldDispatch).rejects.toThrow('STALE_SESSION')
  expect(inspection.draftTicket).toBeNull()
  expect(metadata.regions).toEqual([])
  expect(dispatches.myDispatches).toEqual([])
})

it('sends null when confirming a draft with its description cleared', async () => {
  const store = useInspectionStore()
  const evidence = { id: 10, analysis_id: 'a', ai_result_json: { analysis_id: 'a', candidates: [{ candidate_id: 'c', is_fault_candidate: true, candidate_fault_type: 'LAMP_OUT' }] } } as unknown as FaultEvidenceOut
  store.resumeDraft(ticket(1), [evidence])
  store.decideCandidate(10, 'c', 'confirmed')
  store.selectedMainFaultType = 'LAMP_OUT'
  store.description = '  '
  vi.mocked(ticketsApi.confirmTicketApi).mockResolvedValue({ ...ticket(1), status: 'PENDING_DISPATCH' })
  await store.submitConfirmedOrManual('confirm-key')
  expect(apiClient.get).toHaveBeenCalledExactlyOnceWith('/tickets/1/operation-fence', expect.objectContaining({ sessionGeneration: useAuthStore().sessionGeneration }))
  expect(ticketsApi.confirmTicketApi).toHaveBeenCalledExactlyOnceWith(1, expect.objectContaining({ description: null }), {
    headers: expect.objectContaining({ 'Idempotency-Key': expect.stringMatching(/^[a-f0-9]{64}$/) }),
    sessionGeneration: useAuthStore().sessionGeneration,
  }, expect.any(Function))
})

it('blocks discarding an unknown analysis result, then invalidates it after settling', async () => {
  const store = useInspectionStore()
  const first = deferred<AiCandidatesResponseOut>()
  const second = deferred<AiCandidatesResponseOut>()
  vi.mocked(ticketsApi.analyzeAiCandidatesApi).mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)
  const old = store.analyze('old')
  // While the original request outcome is unknown, discarding must not drop the
  // snapshot or allow a conflicting replacement request.
  expect(() => store.discardAnalysis()).toThrow('ANALYSIS_RESULT_UNKNOWN')
  first.resolve({ ticket: ticket(1), evidences: [] })
  await old
  expect(store.draftTicket?.id).toBe(1)
  expect(store.analyzeInProgress).toBe(false)
  // A known result may be discarded; a newer analysis then loads normally.
  store.discardAnalysis()
  expect(store.draftTicket).toBeNull()
  const current = store.analyze('new')
  second.resolve({ ticket: ticket(2), evidences: [] })
  await current
  expect(store.draftTicket?.id).toBe(2)
  expect(store.analyzeInProgress).toBe(false)
})

it('does not let a late list overwrite a newer completed list', async () => {
  const store = useTicketsStore()
  const first = deferred<Awaited<ReturnType<typeof ticketsApi.listTicketsApi>>>()
  const second = deferred<Awaited<ReturnType<typeof ticketsApi.listTicketsApi>>>()
  vi.mocked(ticketsApi.listTicketsApi).mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)
  const old = store.fetchList({ page: 1 })
  const current = store.fetchList({ page: 2 })
  second.resolve({ items: [ticket(2)], total: 1, page: 2, page_size: 20 })
  await current
  first.resolve({ items: [ticket(1)], total: 1, page: 1, page_size: 20 })
  await old
  expect(store.list.map(item => item.id)).toEqual([2])
  expect(store.filters.page).toBe(2)
  expect(store.loadingList).toBe(false)
})

it('keeps new-session dispatch loading when an old request finishes', async () => {
  const auth = useAuthStore()
  const store = useDispatchesStore()
  const oldPage = deferred<Awaited<ReturnType<typeof dispatchApi.listDispatchesApi>>>()
  const newPage = deferred<Awaited<ReturnType<typeof dispatchApi.listDispatchesApi>>>()
  vi.mocked(dispatchApi.listDispatchesApi).mockReturnValueOnce(oldPage.promise).mockReturnValueOnce(newPage.promise)
  const old = store.fetchMine()
  auth.sessionGeneration++
  const current = store.fetchMine()
  oldPage.resolve({ items: [], total: 0, page: 1, page_size: 100 })
  await expect(old).rejects.toThrow('STALE_SESSION')
  expect(store.loading).toBe(true)
  newPage.resolve({ items: [], total: 0, page: 1, page_size: 100 })
  await current
  expect(store.loading).toBe(false)
})

it('keeps the newest dispatch list for concurrent requests', async () => {
  const store = useDispatchesStore()
  const first = deferred<Awaited<ReturnType<typeof dispatchApi.listDispatchesApi>>>()
  const second = deferred<Awaited<ReturnType<typeof dispatchApi.listDispatchesApi>>>()
  vi.mocked(dispatchApi.listDispatchesApi).mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)
  const old = store.fetchMine()
  const current = store.fetchMine()
  first.resolve({ items: [{ id: 1 } as (typeof store.myDispatches)[number]], total: 1, page: 1, page_size: 100 })
  await old
  expect(store.loading).toBe(true)
  second.resolve({ items: [{ id: 2 } as (typeof store.myDispatches)[number]], total: 1, page: 1, page_size: 100 })
  await current
  expect(store.myDispatches.map(item => item.id)).toEqual([2])
  expect(store.loading).toBe(false)
})

it('rejects an older points response after a newer region selection', async () => {
  const store = useMetadataStore()
  const first = deferred<Awaited<ReturnType<typeof adminApi.listLightingPointsApi>>>()
  const second = deferred<Awaited<ReturnType<typeof adminApi.listLightingPointsApi>>>()
  vi.mocked(adminApi.listLightingPointsApi).mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)
  const old = store.loadPoints(1)
  const current = store.loadPoints(2)
  second.resolve({ items: [{ id: 2 } as (typeof store.points)[number]], total: 1, page: 1, page_size: 100 })
  await current
  first.resolve({ items: [{ id: 1 } as (typeof store.points)[number]], total: 1, page: 1, page_size: 100 })
  await expect(old).rejects.toThrow('STALE_METADATA_RESPONSE')
  expect(store.points.map(item => item.id)).toEqual([2])
})
