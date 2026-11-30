import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { ElMessageBox } from 'element-plus'
import { createMemoryHistory, createRouter } from 'vue-router'
import DispatchBoardView from '@/views/dispatch/DispatchBoardView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useMetadataStore } from '@/stores/metadata'
import { useErrorBannerStore } from '@/stores/errorBanner'

const originalAdapter = apiClient.defaults.adapter
let status = 'PENDING_DISPATCH'
let failDetail = false
let emptyCandidates = false
let multipleTickets = false
let calls: Array<{ url: string, method: string | undefined, body: unknown, params?: Record<string, unknown> }>

beforeEach(() => {
  status = 'PENDING_DISPATCH'
  failDetail = false
  emptyCandidates = false
  multipleTickets = false
  calls = []
  useAuthStore(pinia).clearSession()
  useAuthStore(pinia).token = 'token'
  useAuthStore(pinia).roleCode = 'ADMIN'
  useMetadataStore(pinia).regions = []
  apiClient.defaults.adapter = async config => {
    const url = config.url ?? ''
    const body = typeof config.data === 'string' ? JSON.parse(config.data) : config.data
    calls.push({ url, method: config.method, body, params: config.params })
    if (url === '/tickets/5' && failDetail) {
      const response: AxiosResponse = { data: { error: { code: 'SERVER_ERROR', message: '读取失败' } }, status: 500, statusText: 'Error', headers: new AxiosHeaders(), config }
      throw new AxiosError('failed', undefined, config, undefined, response)
    }
    const ticket = { id: 5, ticket_no: 'T-5', title: '路灯损坏', status, priority: 'P2', fault_type: 'LAMP_OUT', region_id: 1, region_name: '东区', lighting_point_id: 2, evidences: [], rework_orders: [], repair_processes: [], dispatches: [], acceptances: [], timeline: [], created_at: '2026-01-01T00:00:00Z' }
    let data: unknown = ticket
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
    return { data, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
})
afterEach(() => { apiClient.defaults.adapter = originalAdapter; vi.restoreAllMocks(); useErrorBannerStore(pinia).clear(); useAuthStore(pinia).clearSession() })

async function openBoard(interactiveFilters = false, initialRoute = '/dispatch') {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/dispatch', component: DispatchBoardView },
    { path: '/tickets/:ticketId', component: { template: '<div />' } },
  ] })
  await router.push(initialRoute)
  await router.isReady()
  const wrapper = mount(DispatchBoardView, { global: { plugins: [pinia, router], stubs: {
    ElAlert: { props: ['title'], template: '<div>{{ title }}<slot /></div>' }, ElTag: { template: '<span><slot /></span>' },
    ElSelect: interactiveFilters ? { props: ['modelValue'], emits: ['update:modelValue'], template: '<select :value="modelValue" @change="e => { const v = e.target.value; $emit(\u0027update:modelValue\u0027, v !== \u0027\u0027 && !isNaN(Number(v)) ? Number(v) : v) }"><option value=""></option><slot /></select>' } : { template: '<div><slot /></div>' },
    ElOption: interactiveFilters ? { props: ['value', 'label'], template: '<option :value="value">{{ label }}</option>' } : { template: '<div><slot /></div>' },
    ElRow: { template: '<div><slot /></div>' }, ElCol: { template: '<div><slot /></div>' },
  } } })
  await flushPromises()
  return wrapper
}

describe('dispatch board', () => {
  it('records a non-recommended technician choice as a manual dispatch', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockImplementation(() => Promise.resolve('confirm') as ReturnType<typeof ElMessageBox.confirm>)
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url?.endsWith('/dispatch-candidates')) response.data.candidates.push({ account_id: 8, username: 'alternate', full_name: '另一维修员', scope_authorization_id: 12, active_dispatch_count: 1, max_active_dispatch: 5, skill_match: true, on_time_rate: 0.9, recommend_score: 0.8 })
      return response
    }
    const wrapper = await openBoard(true)
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="dispatch-assignee-select"]').setValue('8')
    await wrapper.get('[data-testid="dispatch-confirm-btn"]').trigger('click')
    await flushPromises()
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
    const wrapper = await openBoard(false, '/dispatch?ticketId=5')
    expect(wrapper.get('[data-testid="dispatch-queue-row-T-5"]').attributes('aria-pressed')).toBe('true')
    expect(calls.some(call => call.url === '/tickets/5')).toBe(true)
    wrapper.unmount()
  })

  it('sorts the queue, selects a ticket and applies dispatch filters', async () => {
    multipleTickets = true
    const wrapper = await openBoard(true)
    const rows = wrapper.findAll('[data-testid^="dispatch-queue-row-"]')
    expect(rows.map(row => row.attributes('data-testid'))).toEqual(['dispatch-queue-row-T-6', 'dispatch-queue-row-T-5'])
    expect(rows[0].text()).toContain('超时')
    await wrapper.get('[data-testid="dispatch-queue-row-T-5"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="dispatch-queue-row-T-5"]').attributes('aria-pressed')).toBe('true')
    await wrapper.get('select[aria-label="区域"]').setValue('1')
    await wrapper.get('select[aria-label="优先级"]').setValue('P1')
    await wrapper.get('select[aria-label="调度状态"]').setValue('PENDING_DISPATCH')
    await wrapper.findAll('button').find(button => button.text() === '刷新队列')!.trigger('click')
    await flushPromises()
    expect(calls.filter(call => call.url === '/tickets').at(-1)?.params).toMatchObject({ region_id: 1, priority: 'P1', status: 'PENDING_DISPATCH' })
    wrapper.unmount()
  })

  it('filters overdue queue tickets by keyword and resets both fields', async () => {
    const wrapper = await openBoard()
    await wrapper.get('input[aria-label="关键词"]').setValue(' 东路 ')
    await wrapper.findAll('input[type="checkbox"].tomori-checkbox')[0].setValue(true)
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
    status = 'IN_REPAIR'
    vi.spyOn(ElMessageBox, 'confirm').mockImplementation(() => Promise.resolve('confirm') as ReturnType<typeof ElMessageBox.confirm>)
    const wrapper = await openBoard()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    await wrapper.get('textarea[placeholder="请输入改派原因"]').setValue('原任务需升级')
    await wrapper.findAll('input[type="checkbox"].tomori-checkbox').at(-1)!.setValue(true)
    await wrapper.get('[data-testid="dispatch-confirm-btn"]').trigger('click')
    await flushPromises()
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
    wrapper.unmount()
  })

  it('keeps dispatch unchanged when confirmation is cancelled', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel')
    const wrapper = await openBoard()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="dispatch-confirm-btn"]').trigger('click')
    await flushPromises()
    expect(calls.some(call => call.url === '/tickets/5/dispatch')).toBe(false)
    expect(wrapper.find('[data-testid="dispatch-confirm-btn"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('refreshes candidates if the selected technician becomes ineligible', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockImplementation(() => Promise.resolve('confirm') as ReturnType<typeof ElMessageBox.confirm>)
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      if (config.url === '/tickets/5/dispatch') {
        const response: AxiosResponse = { data: { error: { code: 'DISPATCH_TECHNICIAN_NOT_ELIGIBLE', message: '维修员不再可用' } }, status: 409, statusText: 'Conflict', headers: new AxiosHeaders(), config }
        throw new AxiosError('conflict', undefined, config, undefined, response)
      }
      return next(config)
    }
    const wrapper = await openBoard()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="dispatch-confirm-btn"]').trigger('click')
    await flushPromises()
    expect(calls.filter(call => call.url.endsWith('/dispatch-candidates'))).toHaveLength(2)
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
    vi.spyOn(ElMessageBox, 'confirm').mockImplementation(() => Promise.resolve('confirm') as ReturnType<typeof ElMessageBox.confirm>)
    const wrapper = await openBoard()
    expect(wrapper.get('[data-testid="dispatch-queue-row-T-5"]').text()).toContain('T-5')
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="dispatch-assignee-option-busy"]').attributes('data-eligible')).toBe('false')
    expect(wrapper.get('[data-testid="dispatch-confirm-btn"]').attributes('disabled')).toBeUndefined()
    await wrapper.get('input[placeholder="派工要求或现场提示"]').setValue('请注意断电')
    await wrapper.get('[data-testid="dispatch-confirm-btn"]').trigger('click')
    await flushPromises()
    expect(calls.find(call => call.url === '/tickets/5/dispatch')?.body).toEqual({ technician_account_id: 7, scope_authorization_id: 11, dispatch_mode: 'AUTO_RECOMMENDED', remark: '请注意断电' })
    wrapper.unmount()
  })

  it('requires a reason to reassign an active dispatch', async () => {
    status = 'IN_REPAIR'
    vi.spyOn(ElMessageBox, 'confirm').mockImplementation(() => Promise.resolve('confirm') as ReturnType<typeof ElMessageBox.confirm>)
    const wrapper = await openBoard()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    const submit = wrapper.get('[data-testid="dispatch-confirm-btn"]')
    expect(submit.attributes('disabled')).toBeDefined()
    await wrapper.get('textarea[placeholder="请输入改派原因"]').setValue('原维修员无法继续')
    expect(submit.attributes('disabled')).toBeUndefined()
    await submit.trigger('click')
    await flushPromises()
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
