/// <reference types="node" />
import { webcrypto } from 'node:crypto'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ArcoVue from '@arco-design/web-vue'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { setConfirmContext } from '@/shared/confirm'
import { createMemoryHistory, createRouter } from 'vue-router'
import DispatchBoardView from '@/views/dispatch/DispatchBoardView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useMetadataStore } from '@/stores/metadata'
import { useErrorBannerStore } from '@/stores/errorBanner'
import type { AuthMeOut, DispatchStatus, ScopeAuthorizationOut, TicketStatus } from '@/shared/types'

const originalAdapter = apiClient.defaults.adapter
const validManageScope: ScopeAuthorizationOut = {
  id: 21,
  account_id: 1,
  region_id: 1,
  scope_type: 'MANAGE',
  is_active: true,
  valid_from: '2025-01-01T00:00:00Z',
  valid_to: null,
  granted_by_account_id: null,
  remark: null,
  created_at: '2025-01-01T00:00:00Z',
}
const adminAccount: AuthMeOut['account'] = {
  id: 1,
  username: 'admin',
  full_name: '调度管理员',
  employee_no: null,
  phone: null,
  email: null,
  status: 'ACTIVE',
  role_code: 'ADMIN',
  skills: [],
  max_active_dispatch: 5,
  token_version: 1,
  manager_account_id: null,
  last_login_at: null,
  created_at: '2025-01-01T00:00:00Z',
}
let scopes: ScopeAuthorizationOut[]
let status: TicketStatus
let dispatchStatus: DispatchStatus | undefined
let failDetail = false
let emptyCandidates = false
let multipleTickets = false
let calls: Array<{ url: string, method: string | undefined, body: unknown, params?: Record<string, unknown> }>

enableAutoUnmount(afterEach)
beforeEach(() => {
  vi.stubGlobal('crypto', webcrypto)
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
  scopes = [validManageScope]
  status = 'PENDING_DISPATCH'
  dispatchStatus = undefined
  failDetail = false
  emptyCandidates = false
  multipleTickets = false
  calls = []
  const auth = useAuthStore(pinia)
  auth.clearSession()
  auth.token = 'token'
  useMetadataStore(pinia).regions = []
  apiClient.defaults.adapter = async config => {
    const url = config.url ?? ''
    const body = typeof config.data === 'string' ? JSON.parse(config.data) : config.data
    calls.push({ url, method: config.method, body, params: config.params })
    if (url === '/tickets/5' && failDetail) {
      const response: AxiosResponse = { data: { error: { code: 'SERVER_ERROR', message: '读取失败' } }, status: 500, statusText: 'Error', headers: new AxiosHeaders(), config }
      throw new AxiosError('failed', undefined, config, undefined, response)
    }
    const ticket = { id: 5, ticket_no: 'T-5', title: '路灯损坏', status, priority: 'P2', fault_type: 'LAMP_OUT', region_id: 1, region_name: '东区', lighting_point_id: 2, evidences: [], rework_orders: [], repair_processes: [], dispatches: dispatchStatus ? [{ id: 10, status: dispatchStatus }] : [], acceptances: [], timeline: [], created_at: '2026-01-01T00:00:00Z' }
    let data: unknown = ticket
    if (url === '/auth/me') {
      // The configured grants model stored records. /auth/me returns only grants valid at request time.
      const now = Date.now()
      const activeScopes = scopes.filter(scope =>
        scope.account_id === adminAccount.id && scope.is_active && Date.parse(scope.valid_from) <= now &&
        (scope.valid_to === null || Date.parse(scope.valid_to) > now),
      )
      data = { account: adminAccount, role_code: adminAccount.role_code, scope_authorizations: activeScopes } satisfies AuthMeOut
    }
    if (url === '/sla/scan') data = { marked_overdue: 2, timeout_reassigned: 1, notifications_created: 3 }
    if (url === '/regions') data = [{ id: 1, name: '东区', is_active: true }]
    const second = { ...ticket, id: 6, ticket_no: 'T-6', title: '桥头故障', priority: 'P1', region_name: null, is_sla_overdue: true }
    if (url === '/tickets/6') data = second
    if (url === '/tickets') {
      const items = config.params.status === status ? (multipleTickets ? [ticket, second] : [ticket]) : []
      data = { items, total: items.length, page: 1, page_size: 100 }
    }
    if (url.endsWith('/dispatch-candidates')) data = { candidates: emptyCandidates ? [] : [{ account_id: 7, username: 'tech', full_name: '维修员', scope_authorization_id: 11, active_dispatch_count: 0, max_active_dispatch: 5, recommend_score: 0.9 }], excluded: [{ account_id: 9, username: 'busy', full_name: '满载人员', reason: 'MAX_ACTIVE_DISPATCH', active_dispatch_count: 5, max_active_dispatch: 5 }] }
    if (url.endsWith('/dispatch') || url.endsWith('/reassign')) {
      status = 'DISPATCHED'
      data = { id: 12, ticket_id: 5, ticket_status: status, ticket_priority: 'P2' }
    }
    if (url === '/tickets/5/operation-fence' && config.method === 'get') data = { version: 1, epoch: '11111111-1111-4111-8111-111111111111', generation: '7' }
    return { data, status: url === '/tickets/5/dispatch' && config.method === 'post' ? 201 : 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
})
afterEach(() => { useAuthStore(pinia).clearSession(); apiClient.defaults.adapter = originalAdapter; vi.restoreAllMocks(); vi.unstubAllGlobals(); useErrorBannerStore(pinia).clear() })

async function openBoard(initialRoute = '/dispatch') {
  await useAuthStore(pinia).loadMe()
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/dispatch', component: DispatchBoardView },
    { path: '/tickets/:ticketId', component: { template: '<div />' } },
  ] })
  await router.push(initialRoute)
  await router.isReady()
  const wrapper = mount(DispatchBoardView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
  setConfirmContext(wrapper.vm.$.appContext)
  await flushPromises()
  return wrapper
}

async function choose(wrapper: ReturnType<typeof mount>, labelText: string, optionText: string) {
  const label = wrapper.findAll('label').find(item => item.text().startsWith(labelText))!
  expect(label).toBeDefined()
  expect(Array.from((label.get('input').element as HTMLInputElement).labels ?? [])).toContain(label.element)
  await label.get('.arco-select').trigger('click')
  await flushPromises()
  const option = Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option')).find(item => item.textContent?.includes(optionText) && !item.closest('[style*="display: none"]'))
  expect(option).toBeDefined()
  option!.click()
  await flushPromises()
}

async function respond(text: '确认' | '取消') {
  const findDialog = () => Array.from(document.querySelectorAll('[role="dialog"]')).find(item => ['确认派工', '确认改派工单'].includes(item.getAttribute('aria-label') ?? ''))
  await vi.waitFor(() => expect(findDialog()?.contains(document.activeElement)).toBe(true))
  const dialog = findDialog()!
  const button = Array.from(dialog.querySelectorAll('button')).find(item => item.textContent?.trim() === text)
  expect(button).toBeDefined()
  button!.click()
  await vi.waitFor(() => expect(dialog.isConnected).toBe(false))
  if (text === '确认') {
    const action = dialog.getAttribute('aria-label') === '确认派工' ? 'dispatch' : 'reassign'
    await vi.waitFor(() => expect(calls.filter(call => call.method === 'post' && call.url === `/tickets/5/${action}`)).toHaveLength(1))
  }
  await flushPromises()
}

describe('dispatch board', () => {
  const scopeCases = [
    { name: 'same region at valid_from', scope: {}, allowed: true },
    { name: 'other region during the same window', scope: { region_id: 2 }, allowed: false },
    { name: 'same region before valid_from', scope: { valid_from: '2026-01-01T12:00:01Z' }, allowed: false },
    { name: 'same region at valid_to', scope: { valid_from: '2026-01-01T11:45:00Z', valid_to: '2026-01-01T12:00:00Z' }, allowed: false },
    { name: 'same region during an inactive grant', scope: { is_active: false }, allowed: false },
  ] satisfies Array<{ name: string, scope: Partial<ScopeAuthorizationOut>, allowed: boolean }>

  it.each(scopeCases)('F09 checks dispatch candidate clicks for ADMIN with $name', async ({ scope, allowed }) => {
    vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2026-01-01T12:00:00Z'))
    scopes = [{
      ...validManageScope,
      valid_from: '2026-01-01T12:00:00Z',
      valid_to: '2026-01-01T12:15:00Z',
      ...scope,
    }]
    const wrapper = await openBoard()
    const open = wrapper.get<HTMLButtonElement>('[data-testid="dispatch-open-btn"]')
    expect(calls).toContainEqual(expect.objectContaining({ url: '/auth/me', method: 'get' }))
    expect(calls).toContainEqual(expect.objectContaining({ url: '/tickets/5', method: 'get' }))
    expect(wrapper.get('[data-testid="dispatch-queue-row-T-5"]').attributes('aria-pressed')).toBe('true')
    open.element.click()
    await flushPromises()
    expect(calls.filter(call => call.url === '/tickets/5/dispatch-candidates')).toEqual(allowed
      ? [expect.objectContaining({ method: 'get' })]
      : [])
    expect(open.element.disabled).toBe(!allowed)
    if (allowed) {
      await choose(wrapper, '选择维修人员', '维修员 (tech)')
      expect(wrapper.get('[data-testid="dispatch-assignee-select"]').text()).toContain('维修员 (tech)')
    } else {
      expect(wrapper.find('[data-testid="dispatch-assignee-select"]').exists()).toBe(false)
    }
    expect(calls.filter(call => call.method !== 'get')).toEqual([])
  })

  it.each([
    ['DISPATCHED', 'REJECTED'],
    ['IN_REPAIR', 'ACCEPTED'],
  ] as const)('F09 blocks candidate clicks for %s when the dispatch is %s', async (ticketStatus, previousDispatchStatus) => {
    status = ticketStatus
    dispatchStatus = previousDispatchStatus
    const wrapper = await openBoard()
    const open = wrapper.get<HTMLButtonElement>('[data-testid="dispatch-open-btn"]')
    expect(calls).toContainEqual(expect.objectContaining({ url: '/tickets/5', method: 'get' }))
    expect(wrapper.get('[data-testid="dispatch-queue-row-T-5"]').attributes('aria-pressed')).toBe('true')
    open.element.click()
    await flushPromises()
    expect(calls.filter(call => call.url === '/tickets/5/dispatch-candidates' || call.method !== 'get')).toEqual([])
    expect(open.element.disabled).toBe(true)
    expect(wrapper.find('[data-testid="dispatch-assignee-select"]').exists()).toBe(false)
  })

  it('clears all filter selects on reset and omits them from the queue request', async () => {
    const wrapper = await openBoard()
    await choose(wrapper, '区域', '东区')
    await choose(wrapper, '优先级', 'P1 特急')
    await choose(wrapper, '调度状态', '待派工 (PENDING_DISPATCH)')
    const region = wrapper.findAll('label').find(label => label.text().startsWith('区域'))!
    const priority = wrapper.findAll('label').find(label => label.text().startsWith('优先级'))!
    const state = wrapper.findAll('label').find(label => label.text().startsWith('调度状态'))!
    expect(region.get('.arco-select').text()).toContain('东区')
    await region.get('.arco-select-view-clear-btn').trigger('click')
    await flushPromises()
    expect(region.get('.arco-select').text()).not.toContain('东区')
    expect(region.get('input').attributes('placeholder')).toBe('全部授权区域')
    await choose(wrapper, '区域', '东区')
    const beforeReset = calls.filter(call => call.url === '/tickets').length
    await wrapper.findAll('button').find(button => button.text() === '重置')!.trigger('click')
    await flushPromises()
    expect(region.get('.arco-select').text()).not.toContain('东区')
    expect(priority.get('.arco-select').text()).not.toContain('P1')
    expect(state.get('.arco-select').text()).not.toContain('待派工')
    expect(region.get('input').attributes('placeholder')).toBe('全部授权区域')
    expect(priority.get('input').attributes('placeholder')).toBe('全部优先级')
    expect(state.get('input').attributes('placeholder')).toBe('全部调度态')
    const resetCalls = calls.filter(call => call.url === '/tickets').slice(beforeReset)
    expect(resetCalls.length).toBeGreaterThan(1)
    for (const call of resetCalls) expect(call.params).toMatchObject({ region_id: undefined, priority: undefined })
    expect(resetCalls.map(call => call.params?.status)).toEqual(expect.arrayContaining(['PENDING_DISPATCH', 'MANUAL_REVIEW']))
    wrapper.unmount()
  })

  it('keeps the status for every page of an older queue request after resetting the filters', async () => {
    const wrapper = await openBoard()
    await choose(wrapper, '调度状态', '待派工 (PENDING_DISPATCH)')
    await wrapper.get('input[placeholder="工单号 / 标题 / 点位"]').setValue('原筛选')

    let releaseFirstPage!: () => void
    const firstPage = new Promise<void>(resolve => { releaseFirstPage = resolve })
    const fixtureAdapter = apiClient.defaults.adapter
    if (typeof fixtureAdapter !== 'function') throw new Error('缺少看板测试适配器')
    apiClient.defaults.adapter = async config => {
      const response = await fixtureAdapter(config)
      if (config.url !== '/tickets' || config.params.keyword !== '原筛选') return response
      if (config.params.page === 1) {
        await firstPage
        return { ...response, data: { ...response.data, total: 101 } }
      }
      return { ...response, data: { ...response.data, items: [{ id: 99, ticket_no: 'T-99', status, priority: 'P2' }] } }
    }

    const button = (text: string) => wrapper.findAll('button').find(item => item.text() === text)!
    try {
      await button('刷新队列').trigger('click')
      await flushPromises()
      expect(calls.filter(call => call.url === '/tickets' && call.params?.keyword === '原筛选')
        .map(call => [call.params?.page, call.params?.status])).toEqual([[1, 'PENDING_DISPATCH']])

      await button('重置').trigger('click')
      await flushPromises()
      expect(wrapper.get('[data-testid="dispatch-queue-row-T-5"]').attributes('aria-pressed')).toBe('true')
    } finally {
      releaseFirstPage()
      await flushPromises()
    }

    expect(calls.filter(call => call.url === '/tickets' && call.params?.keyword === '原筛选')
      .map(call => [call.params?.page, call.params?.status])).toEqual([[1, 'PENDING_DISPATCH'], [2, 'PENDING_DISPATCH']])
    expect(wrapper.get('[data-testid="dispatch-queue-row-T-5"]').attributes('aria-pressed')).toBe('true')
    expect(wrapper.find('[data-testid="dispatch-queue-row-T-99"]').exists()).toBe(false)
  })

  it('blocks an open candidate during a failed queue refresh and allows dispatch after retry', async () => {
    const wrapper = await openBoard()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    const submit = wrapper.get<HTMLButtonElement>('[data-testid="dispatch-confirm-btn"]')
    expect(submit.element.disabled).toBe(false)

    let release!: () => void
    const pending = new Promise<void>(resolve => { release = resolve })
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let fail = true
    apiClient.defaults.adapter = async config => {
      if (config.url === '/tickets' && fail) {
        await pending
        const response: AxiosResponse = { data: { error: { code: 'SERVICE_UNAVAILABLE', message: '队列不可用' } }, status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(), config }
        throw new AxiosError('unavailable', undefined, config, undefined, response)
      }
      return next(config)
    }
    await wrapper.get('input[placeholder="工单号 / 标题 / 点位"]').setValue('筛选')
    try {
      await wrapper.findAll('button').find(button => button.text() === '刷新队列')!.trigger('click')
      await flushPromises()
      expect(submit.element.disabled).toBe(true)
      submit.element.click()
      expect(calls.some(call => call.url === '/tickets/5/dispatch' && call.method === 'post')).toBe(false)
    } finally {
      release()
      await flushPromises()
    }
    expect(submit.element.disabled).toBe(true)
    expect(useErrorBannerStore(pinia).banner?.code).toBe('SERVICE_UNAVAILABLE')
    submit.element.click()
    expect(calls.some(call => call.url === '/tickets/5/dispatch' && call.method === 'post')).toBe(false)

    fail = false
    await wrapper.findAll('button').find(button => button.text() === '刷新队列')!.trigger('click')
    await flushPromises()
    expect(submit.element.disabled).toBe(false)
    await submit.trigger('click')
    await respond('确认')
    expect(calls.filter(call => call.url === '/tickets/5/dispatch' && call.method === 'post')).toHaveLength(1)
    wrapper.unmount()
  })

  it('keeps the old queue when a later page fails and restores dispatch after retry', async () => {
    const wrapper = await openBoard()
    await choose(wrapper, '调度状态', '待派工 (PENDING_DISPATCH)')
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    const submit = wrapper.get<HTMLButtonElement>('[data-testid="dispatch-confirm-btn"]')
    expect(submit.element.disabled).toBe(false)
    expect(wrapper.get('[data-testid="dispatch-queue-row-T-5"]').attributes('aria-pressed')).toBe('true')

    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let failSecondPage = true
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url !== '/tickets') return response
      if (config.params.page === 2 && failSecondPage) {
        const errorResponse: AxiosResponse = { data: { error: { code: 'SERVICE_UNAVAILABLE', message: '队列不可用' } }, status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(), config }
        throw new AxiosError('unavailable', undefined, config, undefined, errorResponse)
      }
      const ticket = response.data.items[0]
      const items = config.params.page === 1
        ? [ticket, ...Array.from({ length: 99 }, (_, index) => ({ ...ticket, id: index + 99, ticket_no: `T-${index + 99}` }))]
        : [{ ...ticket, id: 198, ticket_no: 'T-198' }]
      return { ...response, data: { ...response.data, items, total: 101, page: config.params.page } }
    }

    const beforeRefresh = calls.length
    await wrapper.findAll('button').find(button => button.text() === '刷新队列')!.trigger('click')
    await flushPromises()
    expect(calls.slice(beforeRefresh).filter(call => call.url === '/tickets')
      .map(call => [call.params?.page, call.params?.status])).toEqual([[1, 'PENDING_DISPATCH'], [2, 'PENDING_DISPATCH']])
    expect(wrapper.get('[data-testid="dispatch-queue-row-T-5"]').attributes('aria-pressed')).toBe('true')
    expect(wrapper.findAll('[data-testid^="dispatch-queue-row-"]').map(row => row.attributes('data-testid')))
      .toEqual(['dispatch-queue-row-T-5'])
    expect(wrapper.text()).toContain('列表或工单详情需要刷新。请重新加载后再操作。')
    expect(useErrorBannerStore(pinia).banner?.code).toBe('SERVICE_UNAVAILABLE')
    expect(submit.element.disabled).toBe(true)
    submit.element.click()
    expect(calls.filter(call => call.url === '/tickets/5/dispatch' && call.method === 'post')).toEqual([])

    failSecondPage = false
    const beforeRetry = calls.length
    await wrapper.findAll('button').find(button => button.text() === '刷新队列')!.trigger('click')
    await flushPromises()
    expect(calls.slice(beforeRetry).filter(call => call.url === '/tickets')
      .map(call => [call.params?.page, call.params?.status])).toEqual([[1, 'PENDING_DISPATCH'], [2, 'PENDING_DISPATCH']])
    expect(wrapper.find('[data-testid="dispatch-queue-row-T-99"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="dispatch-queue-row-T-198"]').exists()).toBe(true)
    expect(wrapper.text()).not.toContain('列表或工单详情需要刷新。请重新加载后再操作。')
    expect(submit.element.disabled).toBe(false)
    await submit.trigger('click')
    await respond('确认')
    expect(calls.filter(call => call.url === '/tickets/5/dispatch' && call.method === 'post')).toHaveLength(1)
    wrapper.unmount()
  })

  it('ignores an older queue failure after a newer refresh succeeds', async () => {
    const wrapper = await openBoard()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    let release!: () => void
    const pending = new Promise<void>(resolve => { release = resolve })
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let oldRequests = 0
    apiClient.defaults.adapter = async config => {
      if (config.url === '/tickets' && config.params.keyword === '旧筛选') {
        oldRequests++
        await pending
        const response: AxiosResponse = { data: { error: { code: 'SERVICE_UNAVAILABLE', message: '旧请求失败' } }, status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(), config }
        throw new AxiosError('unavailable', undefined, config, undefined, response)
      }
      return next(config)
    }
    await choose(wrapper, '调度状态', '待派工 (PENDING_DISPATCH)')
    await wrapper.get('input[placeholder="工单号 / 标题 / 点位"]').setValue('旧筛选')
    try {
      await wrapper.findAll('button').find(button => button.text() === '刷新队列')!.trigger('click')
      await flushPromises()
      expect(oldRequests).toBe(1)
      await wrapper.findAll('button').find(button => button.text() === '重置')!.trigger('click')
      await flushPromises()
      expect(wrapper.get<HTMLButtonElement>('[data-testid="dispatch-confirm-btn"]').element.disabled).toBe(false)
    } finally {
      release()
      await flushPromises()
    }
    expect(useErrorBannerStore(pinia).banner).toBeNull()
    expect(wrapper.get<HTMLButtonElement>('[data-testid="dispatch-confirm-btn"]').element.disabled).toBe(false)
    await wrapper.get('[data-testid="dispatch-confirm-btn"]').trigger('click')
    await respond('确认')
    expect(calls.filter(call => call.url === '/tickets/5/dispatch' && call.method === 'post')).toHaveLength(1)
    wrapper.unmount()
  })

  it('resets the selected technician when changing tickets and defaults again on reopen', async () => {
    multipleTickets = true
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url?.endsWith('/dispatch-candidates')) response.data.candidates.push({ account_id: 8, username: 'alternate', full_name: '另一维修员', scope_authorization_id: 12, active_dispatch_count: 1, max_active_dispatch: 5, skill_match: true, on_time_rate: 0.9, recommend_score: 0.8 })
      return response
    }
    const wrapper = await openBoard()
    await wrapper.get('[data-testid="dispatch-queue-row-T-5"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    await choose(wrapper, '选择维修人员', '另一维修员 (alternate)')
    expect(wrapper.get('[data-testid="dispatch-assignee-select"]').text()).toContain('另一维修员')
    await wrapper.get('[data-testid="dispatch-queue-row-T-6"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="dispatch-assignee-select"]').exists()).toBe(false)
    expect(calls.some(call => call.method === 'post')).toBe(false)
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="dispatch-assignee-select"]').text()).toContain('维修员')
    expect(wrapper.get('[data-testid="dispatch-assignee-select"]').text()).not.toContain('另一维修员')
    wrapper.unmount()
  })

  it('does not dispatch if the session changes while confirmation is open', async () => {
    const wrapper = await openBoard()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="dispatch-confirm-btn"]').trigger('click')
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="确认派工"]')).not.toBeNull())
    expect(calls.some(call => call.url === '/tickets/5/dispatch')).toBe(false)
    useAuthStore(pinia).clearSession()
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="确认派工"]')).toBeNull())
    await flushPromises()
    expect(calls.some(call => call.url === '/tickets/5/dispatch')).toBe(false)
    wrapper.unmount()
  })

  it('blocks changing the ticket while confirmation owns focus and cancels without writing', async () => {
    multipleTickets = true
    const wrapper = await openBoard()
    await wrapper.get('[data-testid="dispatch-queue-row-T-5"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="dispatch-confirm-btn"]').trigger('click')
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="确认派工"]')?.contains(document.activeElement)).toBe(true))
    await wrapper.get('[data-testid="dispatch-queue-row-T-6"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="dispatch-queue-row-T-5"]').attributes('aria-pressed')).toBe('true')
    expect(calls.some(call => call.url === '/tickets/5/dispatch')).toBe(false)
    await respond('取消')
    expect(calls.some(call => call.url === '/tickets/5/dispatch')).toBe(false)
    wrapper.unmount()
  })

  it('prevents selecting an excluded technician through the real dropdown', async () => {
    const wrapper = await openBoard()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    const select = wrapper.get('[data-testid="dispatch-assignee-select"]')
    await select.trigger('click')
    await flushPromises()
    const excluded = document.querySelector<HTMLElement>('[data-testid="dispatch-assignee-option-busy"]')!
    expect(excluded.classList.contains('arco-select-option-disabled')).toBe(true)
    expect(excluded.textContent).toContain('满载')
    excluded.click()
    await flushPromises()
    expect(select.text()).toContain('维修员')
    expect(select.text()).not.toContain('满载人员')
    document.body.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
    await wrapper.get('[data-testid="dispatch-confirm-btn"]').trigger('click')
    await respond('确认')
    expect(calls.find(call => call.url === '/tickets/5/dispatch')?.body).toMatchObject({ technician_account_id: 7, scope_authorization_id: 11 })
    wrapper.unmount()
  })

  it('records a non-recommended technician choice as a manual dispatch', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url?.endsWith('/dispatch-candidates')) response.data.candidates.push({ account_id: 8, username: 'alternate', full_name: '另一维修员', scope_authorization_id: 12, active_dispatch_count: 1, max_active_dispatch: 5, skill_match: true, on_time_rate: 0.9, recommend_score: 0.8 })
      return response
    }
    const wrapper = await openBoard()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    await choose(wrapper, '选择维修人员', '另一维修员 (alternate)')
    await wrapper.get('[data-testid="dispatch-confirm-btn"]').trigger('click')
    await respond('确认')
    expect(calls.filter(call => call.url === '/tickets/5/dispatch')).toHaveLength(1)
    expect(calls.find(call => call.url === '/tickets/5/dispatch')?.body).toEqual({ technician_account_id: 8, scope_authorization_id: 12, dispatch_mode: 'MANUAL', remark: null })
    wrapper.unmount()
  })

  it.each([false, true])('identifies the selected region when its name is absent (metadata available=%s)', async available => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/regions' && !available) response.data = []
      if (config.url === '/tickets') response.data.items = response.data.items.map((item: { region_name?: string | null }) => ({ ...item, region_name: null }))
      if (config.url === '/tickets/5') response.data.region_name = null
      return response
    }
    const wrapper = await openBoard()
    expect(wrapper.text()).toContain(available ? '东区 (#1)' : '区域 #1')
    expect(wrapper.text()).toContain('T-5')
    expect(calls.some(call => call.method !== 'get')).toBe(false)
    wrapper.unmount()
  })

  it.each([false, true])('orders tickets without priority or deadline last regardless of input order (reversed=%s)', async reversed => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets') {
        const base = { title: '待派单', fault_type: 'LAMP_OUT', region_id: 1, lighting_point_id: 2, status: 'PENDING_DISPATCH', created_at: '2026-01-01T00:00:00Z' }
        const sorted = [
          { ...base, id: 5, ticket_no: 'T-5', priority: 'P1', repair_deadline_at: '2099-01-01T00:00:00Z' },
          { ...base, id: 6, ticket_no: 'T-6', priority: null, repair_deadline_at: '2099-01-01T00:00:00Z' },
          { ...base, id: 7, ticket_no: 'T-7', priority: null, repair_deadline_at: null },
        ]
        const items = config.params.status === 'PENDING_DISPATCH' ? (reversed ? [...sorted].reverse() : sorted) : []
        response.data = { items, total: items.length, page: 1, page_size: 100 }
      }
      return response
    }
    const wrapper = await openBoard()
    expect(wrapper.findAll('[data-testid^="dispatch-queue-row-"]').map(row => row.attributes('data-testid'))).toEqual(['dispatch-queue-row-T-5', 'dispatch-queue-row-T-6', 'dispatch-queue-row-T-7'])
    expect(calls.some(call => call.method !== 'get')).toBe(false)
    wrapper.unmount()
  })

  it('clears the queue when no tickets match and restores it on refresh', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let empty = true
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets' && config.method === 'get' && empty) response.data = { items: [], total: 0, page: 1, page_size: 100 }
      return response
    }
    const wrapper = await openBoard()
    expect(wrapper.text()).toContain('暂无匹配工单')
    expect(wrapper.text()).not.toContain('T-5')
    expect(calls.some(call => call.url === '/tickets/5')).toBe(false)
    empty = false
    await wrapper.findAll('button').find(button => button.text() === '刷新队列')!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('T-5')
    expect(calls.some(call => call.url === '/tickets/5' && call.method === 'get')).toBe(true)
    expect(calls.some(call => call.method !== 'get')).toBe(false)
    wrapper.unmount()
  })

  it('discards candidates returned for a ticket that is no longer selected', async () => {
    multipleTickets = true
    let release: (() => void) | undefined
    const pending = new Promise<void>(resolve => { release = resolve })
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      if (config.url === '/tickets/5/dispatch-candidates') await pending
      return next(config)
    }
    const wrapper = await openBoard()
    await wrapper.get('[data-testid="dispatch-queue-row-T-5"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await wrapper.get('[data-testid="dispatch-queue-row-T-6"]').trigger('click')
    await flushPromises()
    release?.()
    await flushPromises()
    expect(wrapper.get('[data-testid="dispatch-queue-row-T-6"]').attributes('aria-pressed')).toBe('true')
    expect(wrapper.find('[data-testid="dispatch-confirm-btn"]').exists()).toBe(false)
    expect(calls.some(call => call.url === '/tickets/5/dispatch' && call.method === 'post')).toBe(false)
    wrapper.unmount()
  })

  it('blocks dispatch after candidate lookup fails and recovers on retry', async () => {
    useErrorBannerStore(pinia).clear()
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let first = true
    apiClient.defaults.adapter = async config => {
      if (config.url?.endsWith('/dispatch-candidates') && first) {
        first = false
        const response: AxiosResponse = { data: { error: { code: 'SERVICE_UNAVAILABLE', message: '维修员列表暂不可用' } }, status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(), config }
        throw new AxiosError('unavailable', undefined, config, undefined, response)
      }
      return next(config)
    }
    const wrapper = await openBoard()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    expect(useErrorBannerStore(pinia).banner?.code).toBe('SERVICE_UNAVAILABLE')
    expect(wrapper.find('[data-testid="dispatch-confirm-btn"]').exists()).toBe(false)
    expect(calls.some(call => call.url.endsWith('/dispatch') && call.method === 'post')).toBe(false)
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="dispatch-confirm-btn"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.text()).toContain('维修员')
    wrapper.unmount()
  })

  it('prioritizes rework, then orders equal-priority pending tickets by deadline', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets') {
        const base = { title: '待派单', fault_type: 'LAMP_OUT', region_id: 1, lighting_point_id: 2, created_at: '2026-01-01T00:00:00Z' }
        const items = config.params.status === 'REWORK_PENDING_DISPATCH'
          ? [{ ...base, id: 8, ticket_no: 'T-8', status: 'REWORK_PENDING_DISPATCH', priority: 'P3' }]
          : config.params.status === 'PENDING_DISPATCH'
            ? [{ ...base, id: 5, ticket_no: 'T-5', status: 'PENDING_DISPATCH', priority: 'P1', repair_deadline_at: '2099-06-01T00:00:00Z' }, { ...base, id: 6, ticket_no: 'T-6', status: 'PENDING_DISPATCH', priority: 'P1', repair_deadline_at: '2099-01-01T00:00:00Z' }]
            : []
        response.data = { items, total: items.length, page: 1, page_size: 100 }
      }
      return response
    }
    const wrapper = await openBoard()
    expect(wrapper.findAll('[data-testid^="dispatch-queue-row-"]').map(row => row.attributes('data-testid'))).toEqual(['dispatch-queue-row-T-8', 'dispatch-queue-row-T-6', 'dispatch-queue-row-T-5'])
    wrapper.unmount()
  })

  it('selects the queue ticket requested by a deep link', async () => {
    multipleTickets = true
    const wrapper = await openBoard('/dispatch?ticketId=5')
    expect(wrapper.get('[data-testid="dispatch-queue-row-T-5"]').attributes('aria-pressed')).toBe('true')
    expect(calls.some(call => call.url === '/tickets/5')).toBe(true)
    wrapper.unmount()
  })

  it.each([
    ['RESPONSE', '2026-01-01T11:45:00Z', '2026-01-01T13:00:00Z', 'SLA 超时 (RESPONSE) 已超时 15 分钟'],
    ['REPAIR', '2026-01-01T11:45:00Z', '2026-01-01T10:30:00Z', 'SLA 超时 (REPAIR) 已超时 1 小时 30 分'],
  ])('F14 shows the exact overdue duration for the %s deadline', async (stage, responseDeadline, repairDeadline, expected) => {
    vi.spyOn(Date, 'now').mockReturnValue(new Date('2026-01-01T12:00:00Z').getTime())
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/5') {
        Object.assign(response.data, {
          is_sla_overdue: true,
          overdue_stage: stage,
          response_deadline_at: responseDeadline,
          repair_deadline_at: repairDeadline,
        })
      }
      return response
    }
    const wrapper = await openBoard()
    const badge = wrapper.get('[data-testid="workorder-sla-overdue-badge"]')
    expect(badge.attributes('data-overdue-stage')).toBe(stage)
    expect(badge.text()).toBe(expected)
    wrapper.unmount()
  })

  it('sorts the queue, selects a ticket and applies dispatch filters', async () => {
    multipleTickets = true
    const wrapper = await openBoard()
    const rows = wrapper.findAll('[data-testid^="dispatch-queue-row-"]')
    expect(rows.map(row => row.attributes('data-testid'))).toEqual(['dispatch-queue-row-T-6', 'dispatch-queue-row-T-5'])
    expect(rows[0].text()).toContain('超时')
    await wrapper.get('[data-testid="dispatch-queue-row-T-5"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="dispatch-queue-row-T-5"]').attributes('aria-pressed')).toBe('true')
    await choose(wrapper, '区域', '东区')
    await choose(wrapper, '优先级', 'P1 特急')
    await choose(wrapper, '调度状态', '待派工 (PENDING_DISPATCH)')
    await wrapper.findAll('button').find(button => button.text() === '刷新队列')!.trigger('click')
    await flushPromises()
    expect(calls.filter(call => call.url === '/tickets').at(-1)?.params).toMatchObject({ region_id: 1, priority: 'P1', status: 'PENDING_DISPATCH' })
    wrapper.unmount()
  })

  it('filters overdue queue tickets by keyword and resets both fields', async () => {
    const wrapper = await openBoard()
    await wrapper.get('input[placeholder="工单号 / 标题 / 点位"]').setValue(' 东路 ')
    await wrapper.findAll('label').find(label => label.text().includes('仅看 SLA 已超时'))!.get('input').setValue(true)
    await wrapper.findAll('button').find(button => button.text() === '刷新队列')!.trigger('click')
    await flushPromises()
    const searched = calls.filter(call => call.url === '/tickets').at(-1)
    expect(searched?.params).toMatchObject({ keyword: '东路', is_sla_overdue: true })
    await wrapper.findAll('button').find(button => button.text() === '重置')!.trigger('click')
    await flushPromises()
    const reset = calls.filter(call => call.url === '/tickets').at(-1)
    expect(reset?.params).toMatchObject({ keyword: undefined, is_sla_overdue: undefined })
    wrapper.unmount()
  })

  it('submits an explicitly escalated reassignment', async () => {
    status = 'DISPATCHED'
    dispatchStatus = 'PENDING_ACCEPT'
    const wrapper = await openBoard()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    await wrapper.get('textarea[placeholder="请输入改派原因"]').setValue('原任务需升级')
    await wrapper.findAll('label').find(label => label.text().includes('将原派工标记为已升级'))!.get('input').setValue(true)
    await wrapper.get('[data-testid="dispatch-confirm-btn"]').trigger('click')
    await respond('确认')
    expect(calls.find(call => call.url === '/tickets/5/reassign')?.body).toMatchObject({ reason: '原任务需升级', escalate: true })
    wrapper.unmount()
  })

  it('runs a manual SLA scan and reloads the queue with its result', async () => {
    const wrapper = await openBoard()
    const initialLoads = calls.filter(call => call.url === '/tickets').length
    await wrapper.get('[data-testid="sla-scan-trigger-btn"]').trigger('click')
    await flushPromises()
    expect(calls.some(call => call.method === 'post' && call.url === '/sla/scan')).toBe(true)
    expect(calls.filter(call => call.url === '/tickets').length).toBeGreaterThan(initialLoads)
    expect(wrapper.text()).toContain('标记超时 2 条')
    expect(wrapper.text()).toContain('通知创建 3 条')
    const alert = wrapper.findAll('.arco-alert').find(item => item.text().includes('标记超时 2 条'))!
    await alert.get('.arco-alert-close-btn').trigger('click')
    await flushPromises()
    expect(wrapper.text()).not.toContain('标记超时 2 条')
    await wrapper.get('[data-testid="sla-scan-trigger-btn"]').trigger('click')
    await flushPromises()
    expect(calls.filter(call => call.method === 'post' && call.url === '/sla/scan')).toHaveLength(2)
    expect(wrapper.text()).toContain('标记超时 2 条')
    wrapper.unmount()
  })

  it('keeps dispatch unchanged when confirmation is cancelled', async () => {
    const wrapper = await openBoard()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="dispatch-confirm-btn"]').trigger('click')
    await respond('取消')
    expect(calls.some(call => call.url === '/tickets/5/dispatch')).toBe(false)
    expect(wrapper.find('[data-testid="dispatch-confirm-btn"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('refreshes candidates if the selected technician becomes ineligible', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      if (config.url === '/tickets/5/dispatch') {
        calls.push({ url: config.url, method: config.method, body: JSON.parse(String(config.data)) })
        const response: AxiosResponse = { data: { error: { code: 'DISPATCH_TECHNICIAN_NOT_ELIGIBLE', message: '维修员不再可用', message_key: 'error.dispatch_technician_not_eligible', details: null, request_id: 'req-1', timestamp: '2026-01-01T00:00:00Z' } }, status: 422, statusText: 'Unprocessable Entity', headers: new AxiosHeaders({ 'X-Request-Id': 'req-1' }), config }
        throw new AxiosError('conflict', undefined, config, undefined, response)
      }
      return next(config)
    }
    const wrapper = await openBoard()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="dispatch-confirm-btn"]').trigger('click')
    await respond('确认')
    expect(calls.filter(call => call.url === '/tickets/5/dispatch' && call.method === 'post')).toHaveLength(1)
    await vi.waitFor(() => expect(calls.filter(call => call.url.endsWith('/dispatch-candidates'))).toHaveLength(2))
    expect(wrapper.find('[data-testid="dispatch-confirm-btn"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('ignores a candidate response that arrives after the session changes', async () => {
    let release: (() => void) | undefined
    const pending = new Promise<void>(resolve => { release = resolve })
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      if (config.url?.endsWith('/dispatch-candidates')) await pending
      return next(config)
    }
    const wrapper = await openBoard()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    useAuthStore(pinia).clearSession()
    release?.()
    await flushPromises()
    expect(wrapper.find('[data-testid="dispatch-confirm-btn"]').exists()).toBe(false)
    expect(calls.some(call => call.url === '/tickets/5/dispatch')).toBe(false)
    wrapper.unmount()
  })

  it('loads the queue and eligible candidates and submits the recommended technician', async () => {
    const wrapper = await openBoard()
    expect(wrapper.get('[data-testid="dispatch-queue-row-T-5"]').text()).toContain('T-5')
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="dispatch-assignee-select"]').trigger('click')
    await flushPromises()
    const busy = document.querySelector('[data-testid="dispatch-assignee-option-busy"]')!
    expect(busy.getAttribute('data-eligible')).toBe('false')
    expect(busy.getAttribute('data-reason')).toBe('MAX_ACTIVE_DISPATCH')
    expect(busy.classList.contains('arco-select-option-disabled')).toBe(true)
    document.body.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
    await flushPromises()
    expect(wrapper.get('[data-testid="dispatch-confirm-btn"]').attributes('disabled')).toBeUndefined()
    await wrapper.get('input[placeholder="派工要求或现场提示"]').setValue('请注意断电')
    await wrapper.get('[data-testid="dispatch-confirm-btn"]').trigger('click')
    await respond('确认')
    expect(calls.find(call => call.url === '/tickets/5/dispatch')?.body).toEqual({ technician_account_id: 7, scope_authorization_id: 11, dispatch_mode: 'AUTO_RECOMMENDED', remark: '请注意断电' })
    wrapper.unmount()
  })

  it('requires a reason to reassign an active dispatch', async () => {
    status = 'DISPATCHED'
    dispatchStatus = 'ACCEPTED'
    const wrapper = await openBoard()
    const open = wrapper.get<HTMLButtonElement>('[data-testid="dispatch-open-btn"]')
    expect(open.text()).toBe('加载改派候选维修员')
    expect(open.element.disabled).toBe(false)
    open.element.click()
    await flushPromises()
    expect(calls.filter(call => call.url === '/tickets/5/dispatch-candidates')).toEqual([
      expect.objectContaining({ method: 'get' }),
    ])
    expect(calls.filter(call => call.method !== 'get')).toEqual([])
    const submit = wrapper.get('[data-testid="dispatch-confirm-btn"]')
    expect(submit.attributes('disabled')).toBeDefined()
    await wrapper.get('textarea[placeholder="请输入改派原因"]').setValue('原维修员无法继续')
    expect(submit.attributes('disabled')).toBeUndefined()
    await submit.trigger('click')
    await respond('确认')
    expect(calls.find(call => call.url === '/tickets/5/reassign')?.body).toEqual({ technician_account_id: 7, scope_authorization_id: 11, reason: '原维修员无法继续', escalate: false })
    wrapper.unmount()
  })

  it('does not allow dispatch when the detail request fails', async () => {
    failDetail = true
    const wrapper = await openBoard()
    expect(wrapper.text()).toContain('工单详情加载失败')
    expect(wrapper.get('[data-testid="dispatch-open-btn"]').attributes('disabled')).toBeDefined()
    expect(calls.some(call => call.url.endsWith('/dispatch-candidates'))).toBe(false)
    wrapper.unmount()
  })

  it('explains an empty candidate list and disables confirmation', async () => {
    emptyCandidates = true
    const wrapper = await openBoard()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="dispatch-candidate-empty"]').text()).toContain('没有可用维修员')
    expect(wrapper.get('[data-testid="dispatch-confirm-btn"]').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })
})
