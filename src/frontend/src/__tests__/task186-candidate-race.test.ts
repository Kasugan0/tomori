import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { nextTick } from 'vue'
import ArcoVue from '@arco-design/web-vue'
import { AxiosError, AxiosHeaders, type InternalAxiosRequestConfig } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import DispatchBoardView from '@/views/dispatch/DispatchBoardView.vue'
import TicketDetailView from '@/views/tickets/TicketDetailView.vue'
import { apiClient } from '@/shared/api'
import { useUploadLimitsStore } from '@/shared/uploadLimits'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useMetadataStore } from '@/stores/metadata'
import { useTicketsStore } from '@/stores/tickets'

function deferred<T>() {
  let resolvePromise!: (value: T) => void
  let rejectPromise!: (reason: unknown) => void
  let settled = false
  const promise = new Promise<T>((resolve, reject) => { resolvePromise = resolve; rejectPromise = reject })
  return {
    promise,
    get pending() { return !settled },
    resolve(value: T) { settled = true; resolvePromise(value) },
    reject(reason: unknown) { settled = true; rejectPromise(reason) },
  }
}

function candidates(name: string, accountId: number) {
  return {
    candidates: [{ account_id: accountId, username: name, full_name: name, scope_authorization_id: accountId + 10, active_dispatch_count: 0, max_active_dispatch: 5, recommend_score: 0.9 }],
    excluded: [{ account_id: accountId + 100, username: `${name}-excluded`, full_name: `${name}-excluded`, reason: 'MAX_ACTIVE_DISPATCH', active_dispatch_count: 5, max_active_dispatch: 5 }],
  }
}

type Candidates = ReturnType<typeof candidates>
function candidateRequest() {
  return { entered: deferred<InternalAxiosRequestConfig>(), result: deferred<Candidates>() }
}

function ticket(id: number) {
  return { id, ticket_no: `T-${id}`, title: `工单 ${id}`, description: '', status: 'PENDING_DISPATCH', priority: 'P2', fault_type: 'LAMP_OUT', reporter_account_id: 1, region_id: 1, region_name: '东区', lighting_point_id: id, rework_count: 0, is_sla_overdue: false, evidences: [], rework_orders: [], repair_processes: [], dispatches: [], acceptances: [], timeline: [], created_at: '2026-01-01T00:00:00Z' }
}

interface BoardState {
  openCandidateDrawer: () => Promise<void>
  loadingCandidates: boolean
  candidatesData: Candidates | null
  selectedTechAccountId: number | undefined
}
interface DetailState {
  loadDispatchCandidates: (id: number) => Promise<void>
  loadingCandidates: boolean
  candidateList: Candidates['candidates']
  excludedList: Candidates['excluded']
}

let requests: ReturnType<typeof candidateRequest>[]
let candidateUrls: string[]
let wrapper: VueWrapper | undefined
let runs: Promise<void>[]
let restoreState: () => void
let originalAdapter: typeof apiClient.defaults.adapter
let originalTitle: string
let originalStorage: Array<[string, string]>

beforeEach(() => {
  originalAdapter = apiClient.defaults.adapter
  originalTitle = document.title
  originalStorage = Array.from({ length: sessionStorage.length }, (_, index) => {
    const key = sessionStorage.key(index)!
    return [key, sessionStorage.getItem(key)!] as [string, string]
  })
  const auth = useAuthStore(pinia)
  const banner = useErrorBannerStore(pinia)
  const metadata = useMetadataStore(pinia)
  const tickets = useTicketsStore(pinia)
  const limits = useUploadLimitsStore(pinia)
  const savedAuth = { ...auth.$state }
  const savedBanner = { ...banner.$state }
  const savedMetadata = { ...metadata.$state }
  const savedTickets = { ...tickets.$state }
  const savedLimits = { ...limits.$state }
  restoreState = () => {
    Object.assign(auth.$state, savedAuth)
    Object.assign(banner.$state, savedBanner)
    Object.assign(metadata.$state, savedMetadata)
    Object.assign(tickets.$state, savedTickets)
    Object.assign(limits.$state, savedLimits)
  }
  auth.clearSession()
  auth.token = 'candidate-race-token'
  auth.roleCode = 'ADMIN'
  auth.account = { id: 1, username: 'admin', role_code: 'ADMIN' } as NonNullable<typeof auth.account>
  auth.scopeAuthorizations = [{
    id: 1, account_id: 1, region_id: 1, scope_type: 'MANAGE', is_active: true,
    valid_from: '2020-01-01T00:00:00Z', valid_to: null,
    granted_by_account_id: null, remark: null, created_at: '2020-01-01T00:00:00Z',
  }]
  auth.meLoaded = true
  metadata.regions = []
  banner.clear()
  requests = [candidateRequest(), candidateRequest()]
  candidateUrls = []
  runs = []
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
  apiClient.defaults.adapter = async config => {
    const url = config.url ?? ''
    let data: unknown
    if (url.endsWith('/dispatch-candidates')) {
      const request = requests[candidateUrls.length]
      if (!request) throw new Error(`Unexpected candidate request: ${url}`)
      expect(config.headers.get('Authorization')).toBe('Bearer candidate-race-token')
      candidateUrls.push(url)
      request.entered.resolve(config)
      data = await request.result.promise
    } else if (url === '/regions') {
      data = [{ id: 1, name: '东区', is_active: true }]
    } else if (url === '/tickets') {
      const items = config.params.status === 'PENDING_DISPATCH' ? [ticket(5), ticket(6)] : []
      data = { items, total: items.length, page: 1, page_size: 100 }
    } else if (url === '/health') {
      data = { upload_limits: { max_file_bytes: 15728640, max_files: 10, ai_request_timeout_ms: 690000 } }
    } else if (url === '/tickets/5' || url === '/tickets/6') {
      data = ticket(Number(url.split('/').pop()))
    } else {
      throw new Error(`Unexpected request: ${config.method} ${url}`)
    }
    return { data, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
})

afterEach(async () => {
  try {
    wrapper?.unmount()
    wrapper = undefined
    requests.forEach(request => {
      if (request.result.pending) request.result.resolve(candidates('清理维修员', 9))
    })
    await Promise.allSettled(runs)
    restoreState()
  } finally {
    apiClient.defaults.adapter = originalAdapter
    sessionStorage.clear()
    originalStorage.forEach(([key, value]) => sessionStorage.setItem(key, value))
    document.title = originalTitle
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  }
})

async function openView(view: 'board' | 'detail') {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/dispatch', component: DispatchBoardView },
    { path: '/tickets/:ticketId', component: TicketDetailView },
  ] })
  await router.push(view === 'board' ? '/dispatch?ticketId=5' : '/tickets/5')
  await router.isReady()
  const mounted = mount(view === 'board' ? DispatchBoardView : TicketDetailView, {
    attachTo: document.body,
    global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } },
  })
  wrapper = mounted
  await flushPromises()
  const actionButton = view === 'board'
    ? mounted.get('[data-testid="dispatch-open-btn"]')
    : mounted.findAll('button').find(button => button.text() === '立即派工')
  expect(actionButton).toBeDefined()
  expect(actionButton!.attributes('disabled')).toBeUndefined()
  const { setupState } = mounted.vm.$ as unknown as { setupState: BoardState & DetailState }
  const board = setupState
  const detail = setupState
  const currentCandidates = () => view === 'board' ? board.candidatesData : { candidates: detail.candidateList, excluded: detail.excludedList }
  return {
    start() {
      const run = view === 'board' ? board.openCandidateDrawer() : detail.loadDispatchCandidates(5)
      runs.push(run)
      return run
    },
    loading: () => view === 'board' ? board.loadingCandidates : detail.loadingCandidates,
    candidates: currentCandidates,
    assertEmpty() {
      if (view === 'board') {
        expect(board.candidatesData).toBeNull()
        expect(board.selectedTechAccountId).toBeUndefined()
        expect(mounted.find('[data-testid="dispatch-assignee-select"]').exists()).toBe(false)
      } else {
        expect(detail.candidateList).toEqual([])
        expect(detail.excludedList).toEqual([])
      }
    },
    assertCurrent() {
      expect(currentCandidates()).toEqual(candidates('当前维修员', 8))
      if (view === 'board') {
        expect(board.selectedTechAccountId).toBe(8)
        expect(mounted.get('[data-testid="dispatch-assignee-select"]').text()).toContain('当前维修员')
      }
    },
    async aba() {
      if (view === 'board') {
        await mounted.get('[data-testid="dispatch-queue-row-T-6"]').trigger('click')
        await flushPromises()
        await mounted.get('[data-testid="dispatch-queue-row-T-5"]').trigger('click')
        await flushPromises()
        expect(mounted.get('[data-testid="dispatch-queue-row-T-5"]').attributes('aria-pressed')).toBe('true')
      } else {
        await router.push('/tickets/6')
        await flushPromises()
        await router.push('/tickets/5')
        await flushPromises()
        expect(mounted.get('[data-testid="workorder-detail-no"]').text()).toBe('T-5')
      }
    },
  }
}

async function failRequest(request: ReturnType<typeof candidateRequest>, message: string) {
  const config = await request.entered.promise
  request.result.reject(new AxiosError(message, undefined, config, undefined, {
    data: { error: { code: 'SERVER_ERROR', message } }, status: 500, statusText: 'Server Error', headers: new AxiosHeaders(), config,
  }))
}

for (const view of ['board', 'detail'] as const) {
  describe(`${view} candidate request completion barrier`, () => {
    it.each([
      ['same-ticket', 'success'], ['same-ticket', 'failure'],
      ['ABA', 'success'], ['ABA', 'failure'],
    ] as const)('keeps the new request pending after awaiting the old %s %s handler', async (context, outcome) => {
      const page = await openView(view)
      const showError = vi.spyOn(useErrorBannerStore(pinia), 'showFromApiError')
      const oldRun = page.start()
      await requests[0].entered.promise
      if (context === 'ABA') await page.aba()
      const newRun = page.start()
      let newHandled = false
      void newRun.then(() => { newHandled = true })
      await requests[1].entered.promise
      expect(candidateUrls).toEqual(['/tickets/5/dispatch-candidates', '/tickets/5/dispatch-candidates'])
      expect(requests[0].result.pending).toBe(true)
      expect(requests[1].result.pending).toBe(true)
      if (outcome === 'success') requests[0].result.resolve(candidates('旧维修员', 7))
      else await failRequest(requests[0], '旧候选失败')

      // The component's natural async function includes its catch and finally.
      await oldRun
      await nextTick()
      expect(requests[0].result.pending).toBe(false)
      expect(requests[1].result.pending).toBe(true)
      expect(newHandled).toBe(false)
      expect(page.loading()).toBe(true)
      page.assertEmpty()
      expect(showError).not.toHaveBeenCalled()

      requests[1].result.resolve(candidates('当前维修员', 8))
      await newRun
      await nextTick()
      expect(newHandled).toBe(true)
      expect(page.loading()).toBe(false)
      page.assertCurrent()
      expect(showError).not.toHaveBeenCalled()
    })

    it.each(['success', 'failure'] as const)('preserves the current error after awaiting a late ABA old %s handler', async outcome => {
      const page = await openView(view)
      const showError = vi.spyOn(useErrorBannerStore(pinia), 'showFromApiError')
      const oldRun = page.start()
      await requests[0].entered.promise
      await page.aba()
      const newRun = page.start()
      await requests[1].entered.promise
      await failRequest(requests[1], '当前候选失败')
      await newRun
      await nextTick()
      expect(requests[0].result.pending).toBe(true)
      expect(page.loading()).toBe(false)
      page.assertEmpty()
      expect(showError).toHaveBeenCalledTimes(1)
      expect(showError).toHaveBeenCalledWith(expect.objectContaining({ error: expect.objectContaining({ message: '当前候选失败' }) }))
      expect(useErrorBannerStore(pinia).banner?.message).toContain('当前候选失败')
      const currentBanner = { ...useErrorBannerStore(pinia).$state }

      if (outcome === 'success') requests[0].result.resolve(candidates('旧维修员', 7))
      else await failRequest(requests[0], '旧候选失败')
      await oldRun
      await nextTick()
      expect(page.loading()).toBe(false)
      page.assertEmpty()
      expect(showError).toHaveBeenCalledTimes(1)
      expect(useErrorBannerStore(pinia).$state).toEqual(currentBanner)
    })
  })
}
