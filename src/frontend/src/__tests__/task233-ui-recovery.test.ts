import { webcrypto } from 'node:crypto'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import ArcoVue from '@arco-design/web-vue'
import { AxiosError, AxiosHeaders, type AxiosAdapter, type InternalAxiosRequestConfig } from 'axios'
import { disposePinia } from 'pinia'
import type { RoleCode, ScopeAuthorizationOut, TicketStatus } from '@/shared/types'

vi.mock('vue-router', async (importOriginal) => {
  const router = await importOriginal<typeof import('vue-router')>()
  return { ...router, createWebHistory: router.createMemoryHistory }
})

const epoch = '11111111-1111-4111-8111-111111111111'
const newEpoch = '22222222-2222-4222-8222-222222222222'
const now = '2026-01-01T00:00:00Z'
const originalTitle = '巡检现场标题仅发送一次'
const originalDescription = '巡检现场描述仅发送一次'
const initialReason = '同票原调级原因'
const replacementReason = '刷新核对后的新调级理由'
const pending = (id: number) => `[data-ticket-id="${id}"] [data-testid="ticket-operation-pending"]`
const query = '[data-testid="ticket-operation-query"]'
const notice = '[data-testid="ticket-operation-notice"]'
const abandon = '[data-testid="ticket-operation-abandon"]'
const abandonDialogTitle = '弃用工单 #5 的操作？'
const submit = '[data-testid="inspection-submit-btn"]'
const titleInput = 'input[placeholder="请输入工单标题"]'
const descriptionInput = '[data-testid="inspection-fault-desc-input"]'

const roles = { 'inspect-a': 'INSPECTOR', 'inspect-b': 'INSPECTOR', 'admin-a': 'ADMIN' } as const satisfies Record<string, RoleCode>
type User = keyof typeof roles
const userIds = { 'inspect-a': 1, 'inspect-b': 2, 'admin-a': 3 } as const

const point = { id: 2, point_code: 'P-02', name: '测试照明点', road_name: '照明路', region_id: 1, region_name: '测试区域', status: 'ACTIVE' }
function scopesFor(user: User): ScopeAuthorizationOut[] {
  if (roles[user] !== 'INSPECTOR') return []
  return [{
    id: userIds[user], account_id: userIds[user], region_id: point.region_id, scope_type: 'INSPECT',
    is_active: true, valid_from: now, valid_to: null,
    granted_by_account_id: userIds['admin-a'], remark: null, created_at: now,
  }]
}
const evidence = {
  id: 10, evidence_type: 'INSPECTION_PHOTO', analysis_id: 5,
  ai_result_json: {
    image_width: 100, image_height: 100, image_quality: { quality_grade: 'pass', warnings: [] },
    candidates: [{
      candidate_id: 'candidate-a', is_fault_candidate: true, candidate_fault_type: 'LAMP_OUT',
      raw_class: 'lamp_out', fused_confidence: 0.9, bbox_norm: [0.1, 0.2, 0.5, 0.8],
      opencv_roi_metrics: { fusion_status: 'consistent' }, suggested_severity_hint: 'none', diagnostic_summary: '疑似灭灯',
    }],
  },
}

function account(user: User) {
  return { id: userIds[user], username: user, full_name: user, role_code: roles[user], status: 'ACTIVE' }
}

function ticket(id: number, stage: 'draft' | 'confirmed' | 'dispatch', priority = 'P2', overrides: { status?: TicketStatus; reporter_account_id?: number } = {}) {
  return {
    id, ticket_no: `T-${id}`, title: `工单 ${id}`, description: '',
    status: stage === 'draft' ? 'AI_CANDIDATE_PENDING' : 'PENDING_DISPATCH', priority,
    fault_type: 'LAMP_OUT', reporter_account_id: 1, lighting_point_id: point.id,
    region_id: 1, facility_asset_id: null, is_sla_overdue: false, rework_count: 0, created_at: now,
    confirmed_by_inspector: stage === 'confirmed', evidences: stage === 'draft' ? [evidence] : [],
    rework_orders: [], repair_processes: [], dispatches: [], acceptances: [], timeline: [],
    ...overrides,
  }
}

function page<T>(items: T[]) {
  return { items, total: items.length, page: 1, page_size: 100 }
}

function requestError(config: InternalAxiosRequestConfig, status: number, code: string, details: object | null = null) {
  return new AxiosError(code, undefined, config, undefined, {
    config, status, statusText: code, headers: new AxiosHeaders({ 'X-Request-Id': 'req-task233' }),
    data: { error: { code, message: code, message_key: `error.${code}`, details, timestamp: now, request_id: 'req-task233' } },
  })
}

type Request = {
  path: string
  method: string
  authorization: unknown
  body: unknown
  params: unknown
  version: unknown
  epoch: unknown
  baseGeneration: unknown
  operationId: unknown
  key: unknown
}

type Respond = (request: Request, config: InternalAxiosRequestConfig) => unknown

function mockServer(respond: Respond, scopeAuthorizations = scopesFor) {
  const requests: Request[] = []
  const unexpected: Request[] = []
  const adapter: AxiosAdapter = async (config) => {
    const request: Request = {
      path: config.url ?? '', method: config.method ?? '', authorization: config.headers.get('Authorization'),
      body: typeof config.data === 'string' ? JSON.parse(config.data) : config.data,
      params: config.params, version: config.headers.get('X-Operation-Version'),
      epoch: config.headers.get('X-Operation-Epoch'), baseGeneration: config.headers.get('X-Operation-Generation'),
      operationId: config.headers.get('X-Operation-Id'), key: config.headers.get('Idempotency-Key'),
    }
    requests.push(request)
    let data: unknown
    switch (request.path) {
      case '/auth/login': {
        const user = (request.body as { username: User }).username
        data = { access_token: user, token_type: 'bearer', account: account(user) }
        break
      }
      case '/auth/me': {
        const user = String(request.authorization).slice('Bearer '.length) as User
        if (!(user in roles)) throw requestError(config, 401, 'TOKEN_INVALID')
        const at = Date.now()
        const activeScopes = scopeAuthorizations(user).filter((grant) =>
          grant.account_id === userIds[user] && grant.is_active && Date.parse(grant.valid_from) <= at &&
          (grant.valid_to === null || Date.parse(grant.valid_to) > at),
        )
        data = { account: account(user), role_code: roles[user], scope_authorizations: activeScopes }
        break
      }
      case '/auth/logout': data = {}; break
      case '/health': data = { upload_limits: { max_files: 10, max_file_bytes: 15728640, ai_request_timeout_ms: 30000 } }; break
      case '/lighting-points': data = page([point]); break
      case '/facility-assets': data = page([]); break
      case '/evidence/10/raw': data = new Blob(['test evidence'], { type: 'image/png' }); break
      default: data = respond(request, config)
    }
    if (data === undefined) {
      unexpected.push(request)
      throw new Error(`Unexpected request ${request.method} ${request.path}`)
    }
    return { config, data, status: 200, statusText: 'OK', headers: new AxiosHeaders() }
  }
  return { adapter, requests, unexpected }
}

let closeApp: (() => void) | undefined

beforeEach(() => {
  sessionStorage.clear()
  localStorage.clear()
  vi.stubGlobal('crypto', webcrypto)
  vi.stubGlobal('matchMedia', (media: string) => ({
    matches: false, media, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true,
  }))
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
})

afterEach(() => {
  closeApp?.()
  sessionStorage.clear()
  localStorage.clear()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

async function boot(path: string, adapter: AxiosAdapter) {
  closeApp?.()
  vi.resetModules()
  const [app, { pinia }, { router }, { apiClient }, { setConfirmContext }, { useAuthStore }] = await Promise.all([
    import('@/App.vue'), import('@/stores/pinia'), import('@/router'), import('@/shared/api'),
    import('@/shared/confirm'), import('@/stores/auth'),
  ])
  const originalAdapter = apiClient.defaults.adapter
  apiClient.defaults.adapter = adapter
  const auth = useAuthStore(pinia)
  expect(auth.account).toBeNull()
  expect(auth.meLoaded).toBe(false)
  await router.push(path)
  await router.isReady()
  const wrapper = mount(app.default, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
  setConfirmContext(wrapper.vm.$.appContext)
  closeApp = () => {
    closeApp = undefined
    wrapper.unmount()
    disposePinia(pinia)
    apiClient.defaults.adapter = originalAdapter
  }
  await flushPromises()
  return { wrapper, pinia, router }
}

function button(wrapper: VueWrapper, text: string) {
  const result = wrapper.findAll('button').find((item) => item.text() === text)
  if (!result) throw new Error(`Cannot find button ${text}`)
  return result
}

async function login(wrapper: VueWrapper, user: User) {
  await wrapper.get('[data-testid="auth-username-input"]').setValue(user)
  await wrapper.get('input[data-testid="auth-password-input"]').setValue('test-credential')
  await wrapper.get('form').trigger('submit')
  await flushPromises()
}

async function confirmDialog(title: string, label: string) {
  const dialog = document.querySelector(`[role="dialog"][aria-label="${title}"]`)
  expect(dialog).not.toBeNull()
  const target = Array.from(dialog!.querySelectorAll('button')).find((item) => item.textContent?.trim() === label)
  expect(target).toBeDefined()
  target!.click()
  await vi.waitFor(() => expect(dialog!.isConnected).toBe(false))
  await flushPromises()
}

async function selectOption(wrapper: VueWrapper, selector: string, label: string) {
  await wrapper.get(selector).trigger('click')
  await flushPromises()
  const option = Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option'))
    .find((item) => item.textContent?.trim() === label && !item.closest('[style*="display: none"]'))
  expect(option).toBeDefined()
  option!.click()
  await flushPromises()
}

function expectDescriptor(owner: User, kind: string, ticketId: number, attempt: Request) {
  expect(attempt).toMatchObject({
    authorization: `Bearer ${owner}`, version: '1', epoch, baseGeneration: '7',
    key: expect.stringMatching(/^[a-f0-9]{64}$/),
    operationId: expect.stringMatching(/^[a-f0-9-]{36}$/),
  })
  const storageKey = `tomori:ticket-operations:v1:${userIds[owner]}`
  const raw = sessionStorage.getItem(storageKey)
  expect(raw).not.toBeNull()
  expect(JSON.parse(raw!)).toEqual([{
    version: 1, epoch, owner: String(userIds[owner]), ticket: String(ticketId),
    kind, operationId: attempt.operationId, baseGeneration: '7', key: attempt.key,
  }])
  expect(Object.keys(sessionStorage).sort()).toEqual([storageKey, 'tomori_access_token', 'tomori_role_code'].sort())
  expect(localStorage.length).toBe(0)
  return storageKey
}

async function regrade(wrapper: VueWrapper, reason: string) {
  await button(wrapper, '手工调级').trigger('click')
  await selectOption(wrapper, '[aria-label="手工调整工单优先级"] .arco-select', 'P1 特急')
  await wrapper.get('textarea[placeholder="请填写优先级调整理由"]').setValue(reason)
  await button(wrapper, '确认调级').trigger('click')
  await flushPromises()
}

describe('inspector actions use the verified region and authorization window', () => {
  const candidateButton = '逐条处置候选'
  const cancel = '[data-testid="workorder-cancel-btn"]'
  const inWindow = '2026-02-01T12:00:00Z'
  const after = '2026-02-02T12:00:00Z'
  const cases = [
    { label: 'matching scope at its inclusive start', overrides: { valid_from: inWindow, valid_to: after }, allowed: true },
    { label: 'another region', overrides: { region_id: 2 }, allowed: false },
    { label: 'future grant', overrides: { valid_from: after }, allowed: false },
    { label: 'grant at its exclusive end', overrides: { valid_to: inWindow }, allowed: false },
  ] satisfies { label: string; overrides: Partial<ScopeAuthorizationOut>; allowed: boolean }[]

  it.each(cases)('$label', async ({ overrides, allowed }) => {
    vi.spyOn(Date, 'now').mockReturnValue(Date.parse(inWindow))
    const server = mockServer(({ method, path }) => {
      if (method !== 'get') return
      if (path === '/tickets/5') return ticket(5, 'draft', 'P2', { reporter_account_id: 2 })
      if (path === '/tickets/6') return ticket(6, 'dispatch')
      if (path === '/tickets/7') return ticket(7, 'dispatch', 'P2', { reporter_account_id: 2 })
      if (path === '/tickets/8') return ticket(8, 'dispatch', 'P2', { status: 'PENDING_ACCEPTANCE' })
    }, (user) => scopesFor(user).map((grant) => ({ ...grant, ...overrides })))
    const { wrapper, router } = await boot('/tickets/5', server.adapter)
    await login(wrapper, 'inspect-a')
    const expectTicket = async (id: number) => {
      await vi.waitFor(() => expect(wrapper.get('[data-testid="workorder-detail-no"]').text()).toBe(`T-${id}`))
    }
    const expectCancel = (enabled: boolean) => {
      expect(wrapper.get(cancel).attributes('disabled') === undefined).toBe(enabled)
    }
    await expectTicket(5)
    expectCancel(allowed)
    expect(wrapper.findAll('button').some((item) => item.text() === candidateButton)).toBe(allowed)
    if (allowed) {
      await button(wrapper, candidateButton).trigger('click')
      await vi.waitFor(() => expect(router.currentRoute.value.path).toBe('/inspection/new'))
      await wrapper.get('[data-testid="inspection-candidate-confirm-0"]').trigger('click')
      const leaving = router.push('/tickets/5')
      await flushPromises()
      await confirmDialog('离开确认', '离开')
      await leaving
      await expectTicket(5)
    } else {
      await wrapper.get(cancel).trigger('click')
      expect(router.currentRoute.value.path).toBe('/tickets/5')
    }

    await router.push('/tickets/6')
    await expectTicket(6)
    expectCancel(allowed)
    await router.push('/tickets/7')
    await expectTicket(7)
    expectCancel(false)
    await router.push('/tickets/8')
    await expectTicket(8)
    expect(wrapper.text().includes('巡查员现场验收结论')).toBe(allowed)
    expectCancel(false)

    expect(server.requests.filter(({ path }) => path === '/auth/me').map(({ authorization }) => authorization))
      .toEqual(['Bearer inspect-a'])
    expect(server.requests.filter(({ method, path }) => method !== 'get' && !path.startsWith('/auth/'))).toEqual([])
    expect(server.requests.filter(({ path }) => path.endsWith('/operation-fence'))).toEqual([])
    expect(server.unexpected).toEqual([])
  })

  it('rechecks the grant when the inspector confirms an already open cancellation dialog', async () => {
    const deadline = Date.parse(after)
    const clock = vi.spyOn(Date, 'now').mockReturnValue(deadline - 60_000)
    const server = mockServer(({ method, path }) => {
      if (method === 'get' && path === '/tickets/5') return ticket(5, 'dispatch')
    }, (user) => scopesFor(user).map((grant) => ({ ...grant, valid_to: after })))
    const { wrapper } = await boot('/tickets/5', server.adapter)
    await login(wrapper, 'inspect-a')
    const confirm = '[data-testid="workorder-cancel-confirm-btn"]'
    await vi.waitFor(() => expect(wrapper.get('[data-testid="workorder-detail-no"]').text()).toBe('T-5'))
    await wrapper.get('[data-testid="workorder-cancel-reason-input"]').setValue('重复报障')
    expect(wrapper.get(confirm).attributes('disabled')).toBeUndefined()
    await wrapper.get(confirm).trigger('click')
    await flushPromises()
    clock.mockReturnValue(deadline)
    await confirmDialog('确认撤销误报', '确认撤销')
    expect(server.requests.filter(({ path }) => path.startsWith('/tickets/5/'))).toEqual([])
    expect(server.unexpected).toEqual([])
  })
})

describe('durable ticket recovery through rebuilt routes', () => {
  it('restores inspection confirmation without a draft and isolates tickets and reauthenticated accounts', async () => {
    let committed = false
    let descriptorAtSend: string | null = null
    const server = mockServer((request, config) => {
      if (request.method === 'get' && request.path === '/tickets/5') return ticket(5, committed ? 'confirmed' : 'draft')
      if (request.method === 'get' && request.path === '/tickets/6') return ticket(6, 'dispatch')
      if (request.method === 'get' && request.path === '/tickets/5/operation-fence') return { version: 1, epoch, generation: '7' }
      if (request.method === 'post' && request.path === '/tickets/5/confirm') {
        descriptorAtSend = sessionStorage.getItem('tomori:ticket-operations:v1:1')
        throw new AxiosError('Lost inspection response', 'ERR_NETWORK', config)
      }
      if (request.method === 'get' && /^\/tickets\/5\/operations\/[^/]+$/.test(request.path)) {
        return committed ? { status: 'COMMITTED', response_status: 200, response_body: ticket(5, 'confirmed') } : { status: 'UNKNOWN' }
      }
    })

    const first = await boot('/tickets/5', server.adapter)
    await login(first.wrapper, 'inspect-a')
    await vi.waitFor(() => expect(first.wrapper.get('[data-testid="workorder-detail-no"]').text()).toBe('T-5'))
    await button(first.wrapper, '逐条处置候选').trigger('click')
    await vi.waitFor(() => expect(first.router.currentRoute.value.path).toBe('/inspection/new'))
    await first.wrapper.get('[data-testid="inspection-candidate-confirm-0"]').trigger('click')
    await selectOption(first.wrapper, '[data-testid="inspection-fault-type-select"]', '灭灯')
    await first.wrapper.get(titleInput).setValue(originalTitle)
    await first.wrapper.get(descriptionInput).setValue(originalDescription)
    expect(first.wrapper.get(submit).attributes('disabled')).toBeUndefined()
    await first.wrapper.get(submit).trigger('click')
    await confirmDialog('提交故障工单确认', '确认提交')
    const confirmation = () => server.requests.filter(({ method, path }) => method === 'post' && path === '/tickets/5/confirm')
    await vi.waitFor(() => expect(confirmation()).toHaveLength(1))
    const [attempt] = confirmation()
    expect(attempt.body).toMatchObject({
      title: originalTitle, description: originalDescription, fault_type: 'LAMP_OUT',
      candidate_decisions: [{ evidence_id: 10, candidate_id: 'candidate-a', decision: 'confirmed' }],
    })
    const storageKey = expectDescriptor('inspect-a', 'confirm', 5, attempt)
    expect(descriptorAtSend).toBe(sessionStorage.getItem(storageKey))
    const fenceRead = server.requests.findIndex(({ method, path }) => method === 'get' && path === '/tickets/5/operation-fence')
    expect(fenceRead).toBeGreaterThanOrEqual(0)
    expect(fenceRead).toBeLessThan(server.requests.indexOf(attempt))
    const check = () => server.requests.filter(({ path }) => path === `/tickets/5/operations/${attempt.operationId}`)

    const refreshed = await boot('/inspection/new', server.adapter)
    expect(refreshed.pinia).not.toBe(first.pinia)
    expect(refreshed.router).not.toBe(first.router)
    const { wrapper, router } = refreshed
    await vi.waitFor(() => expect(wrapper.find(pending(5)).exists()).toBe(true))
    expect(wrapper.get(abandon).attributes('disabled')).toBeUndefined()
    expect(wrapper.find('[data-testid="inspection-confirm-payload"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="inspection-confirm-retry"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="inspection-candidate-confirm-0"]').exists()).toBe(false)
    expect(wrapper.get<HTMLInputElement>(titleInput).element.value).toBe('')
    expect(wrapper.get<HTMLTextAreaElement>(descriptionInput).element.value).toBe('')
    expect(wrapper.get(submit).attributes('disabled')).toBeDefined()
    expect(check()).toHaveLength(0)
    await wrapper.get(abandon).trigger('click')
    await confirmDialog(abandonDialogTitle, '保留操作')
    expect(server.requests.some(({ path }) => path.endsWith('/abandon'))).toBe(false)
    expect(sessionStorage.getItem(storageKey)).toBe(descriptorAtSend)
    await wrapper.get(query).trigger('click')
    await vi.waitFor(() => expect(wrapper.get(pending(5)).text()).toContain('未确定'))
    expect(check()).toHaveLength(1)
    expect(check()[0]).toMatchObject({ method: 'get', authorization: 'Bearer inspect-a', params: { version: 1, epoch, kind: 'confirm', base_generation: '7' } })
    expect(wrapper.find(pending(5)).exists()).toBe(true)
    expect(sessionStorage.getItem(storageKey)).toBe(descriptorAtSend)

    await router.push('/tickets/5')
    await flushPromises()
    expect(wrapper.findAll('button').some((item) => item.text() === '逐条处置候选' && item.attributes('disabled') === undefined)).toBe(false)
    await router.push('/tickets/6')
    await flushPromises()
    expect(wrapper.get('[data-testid="workorder-detail-no"]').text()).toBe('T-6')
    expect(wrapper.find(query).exists()).toBe(false)
    await router.push('/tickets/5')
    await flushPromises()
    expect(wrapper.find(pending(5)).exists()).toBe(true)
    expect(wrapper.findAll('button').some((item) => item.text() === '逐条处置候选' && item.attributes('disabled') === undefined)).toBe(false)

    await wrapper.get('[data-testid="auth-logout-btn"]').trigger('click')
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe('/login'))
    const other = await boot('/tickets/5', server.adapter)
    await login(other.wrapper, 'inspect-b')
    await vi.waitFor(() => expect(other.wrapper.get('[data-testid="workorder-detail-no"]').text()).toBe('T-5'))
    expect(other.wrapper.find(query).exists()).toBe(false)
    expect(button(other.wrapper, '逐条处置候选').attributes('disabled')).toBeUndefined()
    expect(sessionStorage.getItem(storageKey)).toBe(descriptorAtSend)
    expect(check()).toHaveLength(1)

    await other.wrapper.get('[data-testid="auth-logout-btn"]').trigger('click')
    await vi.waitFor(() => expect(other.router.currentRoute.value.path).toBe('/login'))
    const returning = await boot('/tickets/5', server.adapter)
    await login(returning.wrapper, 'inspect-a')
    await vi.waitFor(() => expect(returning.wrapper.find(pending(5)).exists()).toBe(true))
    expect(returning.wrapper.findAll('button').some((item) => item.text() === '逐条处置候选' && item.attributes('disabled') === undefined)).toBe(false)
    expect(server.requests.filter(({ path }) => path === '/auth/me').map(({ authorization }) => authorization))
      .toEqual(['Bearer inspect-a', 'Bearer inspect-a', 'Bearer inspect-b', 'Bearer inspect-a'])

    await returning.router.push('/inspection/new')
    await flushPromises()
    expect(returning.wrapper.get<HTMLInputElement>(titleInput).element.value).toBe('')
    committed = true
    await returning.wrapper.get(query).trigger('click')
    await vi.waitFor(() => expect(returning.wrapper.get(notice).text()).toContain('已提交'))
    expect(returning.router.currentRoute.value.path).toBe('/inspection/new')
    expect(returning.wrapper.find(query).exists()).toBe(false)
    await returning.router.push('/tickets/5')
    await vi.waitFor(() => expect(returning.wrapper.get('[data-testid="workorder-detail-confirmed-badge"]').text()).toContain('巡查员已确认'))
    expect(sessionStorage.getItem(storageKey)).toBeNull()
    expect(Object.keys(sessionStorage).sort()).toEqual(['tomori_access_token', 'tomori_role_code'])
    expect(localStorage.length).toBe(0)
    expect(check()).toHaveLength(2)
    expect(confirmation()).toEqual([attempt])
    expect(server.unexpected).toEqual([])
  })

  it.each(['FENCED_RESULT_UNKNOWN', 'OLD_EPOCH_RESULT_UNKNOWN', 'ABANDONED_SAFE'] as const)('keeps writes locked after %s until a fresh detail read succeeds', async (status) => {
    let resolving = false
    let refreshedDetailFails = true
    let showRestoredDraft = false
    let priority = 'P2'
    const nextEpoch = status === 'OLD_EPOCH_RESULT_UNKNOWN' ? newEpoch : epoch
    const isAbandon = status === 'ABANDONED_SAFE'
    const server = mockServer((request, config) => {
      if (request.method === 'get' && request.path === '/tickets/5') {
        if (resolving && refreshedDetailFails) throw requestError(config, 503, 'SERVICE_UNAVAILABLE')
        return ticket(5, showRestoredDraft ? 'draft' : 'dispatch', priority)
      }
      if (request.method === 'get' && request.path === '/tickets/5/operation-fence') {
        return resolving ? { version: 1, epoch: nextEpoch, generation: '8' } : { version: 1, epoch, generation: '7' }
      }
      if (request.method === 'post' && request.path === '/tickets/5/regrade') {
        if (!resolving) throw new AxiosError('Lost regrade response', 'ERR_NETWORK', config)
        priority = 'P1'
        return ticket(5, 'dispatch', priority)
      }
      if (isAbandon && request.method === 'post' && /^\/tickets\/5\/operations\/[^/]+\/abandon$/.test(request.path)) {
        resolving = true
        return { status }
      }
      if (!isAbandon && request.method === 'get' && /^\/tickets\/5\/operations\/[^/]+$/.test(request.path)) {
        resolving = true
        if (status === 'OLD_EPOCH_RESULT_UNKNOWN') throw requestError(config, 409, 'OPERATION_OLD_EPOCH', { operation_status: status })
        return { status }
      }
    })
    const first = await boot('/tickets/5', server.adapter)
    await login(first.wrapper, 'admin-a')
    await vi.waitFor(() => expect(button(first.wrapper, '手工调级').exists()).toBe(true))
    await regrade(first.wrapper, initialReason)
    const writes = () => server.requests.filter(({ method, path }) => method === 'post' && path === '/tickets/5/regrade')
    await vi.waitFor(() => expect(writes()).toHaveLength(1))
    const [original] = writes()
    const storageKey = expectDescriptor('admin-a', 'regrade', 5, original)
    expect(original.body).toEqual({ priority: 'P1', reason: initialReason })

    const { wrapper } = await boot('/tickets/5', server.adapter)
    expect(wrapper.find(pending(5)).exists()).toBe(true)
    expect(wrapper.text()).not.toContain(initialReason)
    expect(wrapper.find('[data-testid="ticket-intent-summary"]').exists()).toBe(false)
    expect(wrapper.findAll('button').some((item) => ['原样重试', '手工调级'].includes(item.text()))).toBe(false)
    const operationPath = `/tickets/5/operations/${original.operationId}${isAbandon ? '/abandon' : ''}`
    if (isAbandon) {
      await wrapper.get(abandon).trigger('click')
      const dialog = document.querySelector(`[role="dialog"][aria-label="${abandonDialogTitle}"]`)
      expect(dialog?.textContent).toContain('同一账号在同一工单、同一操作代次')
      expect(dialog?.textContent).toContain('其他标签页')
      await confirmDialog(abandonDialogTitle, '保留操作')
      expect(server.requests.some(({ path }) => path === operationPath)).toBe(false)
      expect(sessionStorage.getItem(storageKey)).not.toBeNull()
      await wrapper.get(abandon).trigger('click')
      await confirmDialog(abandonDialogTitle, '确认弃用')
    } else {
      await wrapper.get(query).trigger('click')
    }
    await vi.waitFor(() => expect(wrapper.find(notice).exists()).toBe(true))
    expect(wrapper.get(notice).text()).toContain(isAbandon ? '弃用' : '未知')
    expect(wrapper.find(query).exists()).toBe(false)
    expect(sessionStorage.getItem(storageKey)).toBeNull()
    expect(server.requests.slice(-2).map(({ path }) => path)).toEqual([operationPath, '/tickets/5'])
    if (isAbandon) {
      expect(server.requests.find(({ path }) => path === operationPath)).toMatchObject({
        method: 'post', authorization: 'Bearer admin-a', body: { version: 1, epoch, kind: 'regrade', base_generation: '7' },
      })
    }
    expect(wrapper.text()).toContain('工单详情需要刷新')
    expect(wrapper.findAll('button').some((item) => item.text() === '手工调级')).toBe(false)
    expect(writes()).toEqual([original])

    refreshedDetailFails = false
    showRestoredDraft = status === 'OLD_EPOCH_RESULT_UNKNOWN'
    await button(wrapper, '重新加载详情').trigger('click')
    await vi.waitFor(() => expect(wrapper.text()).not.toContain('工单详情需要刷新'))
    if (showRestoredDraft) {
      expect(wrapper.findAll('button').some((item) => item.text() === '手工调级')).toBe(false)
      showRestoredDraft = false
      await button(wrapper, '刷新详情').trigger('click')
    }
    await vi.waitFor(() => expect(button(wrapper, '手工调级').exists()).toBe(true))
    expect(wrapper.get(notice).text()).toContain(isAbandon ? '弃用' : '未知')
    expect(writes()).toEqual([original])
    await regrade(wrapper, replacementReason)
    await vi.waitFor(() => expect(writes()).toHaveLength(2))
    const replacement = writes()[1]
    expect(replacement).toMatchObject({
      authorization: 'Bearer admin-a', version: '1', epoch: nextEpoch, baseGeneration: '8',
      body: { priority: 'P1', reason: replacementReason },
    })
    expect(replacement.key).not.toBe(original.key)
    expect(replacement.operationId).not.toBe(original.operationId)
    expect(sessionStorage.getItem(storageKey)).toBeNull()
    expect(server.unexpected).toEqual([])
  })
})
