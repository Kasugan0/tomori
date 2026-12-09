import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ArcoVue from '@arco-design/web-vue'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { AxiosHeaders, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios'
import { createPinia } from 'pinia'
import { createMemoryHistory, createRouter } from 'vue-router'
import RepairDetailView from '@/views/repair/RepairDetailView.vue'
import { apiClient } from '@/shared/api'
import { useAuthStore } from '@/stores/auth'
import { useDispatchesStore } from '@/stores/dispatches'
import type { DispatchRecordOut } from '@/shared/types'

function controlledResponse() {
  let resolve!: (value: AxiosResponse) => void
  let reject!: (reason: Error) => void
  const promise = new Promise<AxiosResponse>((done, fail) => { resolve = done; reject = fail })
  let config: InternalAxiosRequestConfig | undefined
  return {
    request(requestConfig: InternalAxiosRequestConfig) { config = requestConfig; return promise },
    succeed(data: unknown) {
      expect(config).toBeDefined()
      resolve(response(config!, data))
    },
    fail() {
      expect(config).toBeDefined()
      reject(new Error('旧请求失败'))
    },
  }
}

function response(config: InternalAxiosRequestConfig, data: unknown): AxiosResponse {
  return { config, data, status: 200, statusText: 'OK', headers: new AxiosHeaders() }
}

const originalAdapter = apiClient.defaults.adapter
const safetyIds = ['power-isolated', 'voltage-verified-zero', 'insulation-intact', 'grounding-connected', 'ppe-worn']
const technicianId = 7
const dispatches = [
  { id: 1, ticket_id: 11, status: 'ACCEPTED', technician_account_id: technicianId, region_id: 1, ticket_no: 'T-11' },
  { id: 2, ticket_id: 22, status: 'ACCEPTED', technician_account_id: technicianId, region_id: 1, ticket_no: 'T-22' },
] as DispatchRecordOut[]

function page(items: DispatchRecordOut[]) {
  return { items, total: items.length, page: 1, page_size: 100 }
}

function ticket(id: number, title: string, records = dispatches.filter(dispatch => dispatch.ticket_id === id), repairProcesses: ReturnType<typeof process>[] = []) {
  return { id, title, evidences: [], status: 'IN_REPAIR', dispatches: records, repair_processes: repairProcesses }
}

function process(id: number, repairSummary: string) {
  return { id, dispatch_record_id: 1, ticket_id: 11, technician_account_id: technicianId, arrived_at: '2026-01-01T00:00:00Z', electrical_safety_checked: true, safety_note: '安全记录', root_cause: null, repair_summary: repairSummary }
}

function ordinaryResponse(config: InternalAxiosRequestConfig) {
  if (config.url === '/health') return response(config, { upload_limits: { max_files: 2, max_file_bytes: 100, ai_request_timeout_ms: 1000 } })
  if (config.url === '/dispatches') return response(config, page(dispatches))
  if (config.url === '/tickets/11') return response(config, ticket(11, '当前 A 工单'))
  if (config.url === '/tickets/22') return response(config, ticket(22, 'B 工单'))
  throw new Error(`unexpected request: ${config.method} ${config.url}`)
}

enableAutoUnmount(afterEach)
beforeEach(() => {
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
})
afterEach(() => {
  apiClient.defaults.adapter = originalAdapter
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

async function openDetail() {
  const pinia = createPinia()
  const technician = useAuthStore(pinia)
  technician.account = {
    id: technicianId, username: 'technician', full_name: '维修员', employee_no: null,
    phone: null, email: null, status: 'ACTIVE', role_code: 'TECHNICIAN', skills: [],
    max_active_dispatch: 5, token_version: 0, manager_account_id: null,
    last_login_at: null, created_at: '2026-01-01T00:00:00Z',
  }
  const store = useDispatchesStore(pinia)
  store.myDispatches = [...dispatches]
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/repairs/:dispatchId', component: RepairDetailView },
  ] })
  await router.push('/repairs/1')
  await router.isReady()
  const wrapper = mount(RepairDetailView, { global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
  await flushPromises()
  const reload = () => (wrapper.vm as unknown as { loadDetail(): Promise<void> }).loadDetail()
  const refreshButton = () => wrapper.findAll('button').find(button => button.text() === '刷新')!
  return { wrapper, router, store, reload, refreshButton }
}

async function prepareCompletion(wrapper: ReturnType<typeof mount>) {
  await wrapper.get('[data-testid="repair-arrival-checkin-btn"]').trigger('click')
  await wrapper.get('[data-testid="repair-safety-checkbox"] input').setValue(true)
  for (const id of safetyIds) await wrapper.get(`[data-testid="repair-safety-item-${id}"] input`).setValue(true)
  await wrapper.get('[data-testid="repair-safety-note-input"]').setValue('  断电验电完成  ')
  await wrapper.get('[data-testid="repair-process-note-input"]').setValue('  更换驱动  ')
  await wrapper.get('[data-testid="repair-root-cause-input"]').setValue('  驱动故障  ')
}

describe('task186 repair deadline ownership', () => {
  it.each([
    { status: 'PENDING_ACCEPT', accept: '2026-12-02T06:00:00Z', repair: '2026-12-02T09:00:00Z', acceptOverdue: true, repairOverdue: false },
    { status: 'PENDING_ACCEPT', accept: '2026-12-02T09:00:00Z', repair: '2026-12-02T05:00:00Z', acceptOverdue: false, repairOverdue: true },
    { status: 'ACCEPTED', accept: '2026-12-02T06:00:00Z', repair: '2026-12-02T09:00:00Z', acceptOverdue: false, repairOverdue: false },
    { status: 'ACCEPTED', accept: '2026-12-02T09:00:00Z', repair: '2026-12-02T05:00:00Z', acceptOverdue: false, repairOverdue: true },
    { status: 'COMPLETED', accept: '2026-12-02T06:00:00Z', repair: '2026-12-02T05:00:00Z', acceptOverdue: false, repairOverdue: false },
  ] as const)('marks each applicable deadline independently for $status / $accept / $repair', async ({ status, accept, repair, acceptOverdue, repairOverdue }) => {
    vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2026-12-02T07:00:00Z'))
    const dispatch = { ...dispatches[0], status, accept_deadline_at: accept, repair_deadline_at: repair }
    apiClient.defaults.adapter = config => Promise.resolve(config.url === '/tickets/11'
      ? response(config, ticket(11, 'A 工单', [dispatch]))
      : ordinaryResponse(config))
    const { wrapper } = await openDetail()
    const deadlines = wrapper.findAll('.deadline-facts > .meta-item')
    expect(deadlines).toHaveLength(2)
    const acceptField = deadlines[0]
    const repairField = deadlines[1]
    expect(acceptField.text()).toContain('接单截止')
    expect(repairField.text()).toContain('维修截止时间')
    expect(acceptField.find('.overdue-text').exists()).toBe(acceptOverdue)
    expect(repairField.find('.overdue-text').exists()).toBe(repairOverdue)
    if (acceptOverdue) expect(acceptField.text()).toContain('（已超时 1 小时 0 分）')
    else expect(acceptField.text()).not.toContain('已超时')
    if (repairOverdue) expect(repairField.text()).toContain('（已超时 2 小时 0 分）')
    else expect(repairField.text()).not.toContain('已超时')
    expect(acceptField.text()).not.toMatch(/（\s*）/)
    expect(repairField.text()).not.toMatch(/（\s*）/)
    expect(wrapper.get('.repair-overview').classes().includes('is-overdue-card')).toBe(acceptOverdue || repairOverdue)
  })

  it('uses the displayed ticket repair deadline when the dispatch has no repair deadline', async () => {
    vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2026-12-02T07:00:00Z'))
    const dispatch = { ...dispatches[0], accept_deadline_at: '2026-12-02T09:00:00Z', repair_deadline_at: null }
    apiClient.defaults.adapter = config => Promise.resolve(config.url === '/tickets/11'
      ? response(config, { ...ticket(11, 'A 工单', [dispatch]), repair_deadline_at: '2026-12-02T05:00:00Z' })
      : ordinaryResponse(config))
    const { wrapper } = await openDetail()
    const deadlines = wrapper.findAll('.deadline-facts > .meta-item')
    expect(deadlines[0].find('.overdue-text').exists()).toBe(false)
    expect(deadlines[1].get('.overdue-text').text()).toContain('（已超时 2 小时 0 分）')
    expect(wrapper.get('.repair-overview').classes()).toContain('is-overdue-card')
  })
})

describe('task186 repair request ownership', () => {
  it.each(['success', 'failure'] as const)('keeps the latest A pending after the first A %s and finally have completed', async outcome => {
    const oldTicket = controlledResponse()
    const latestTicket = controlledResponse()
    let phase: 'initial' | 'old' | 'latest' = 'initial'
    apiClient.defaults.adapter = config => {
      if (phase === 'old' && config.url === '/tickets/11') return oldTicket.request(config)
      if (phase === 'latest' && config.url === '/tickets/11') return latestTicket.request(config)
      return Promise.resolve(ordinaryResponse(config))
    }
    const { wrapper, router, reload, refreshButton } = await openDetail()
    expect(wrapper.text()).toContain('当前 A 工单')
    phase = 'old'
    const oldLoad = reload()
    await flushPromises()
    await router.push('/repairs/2')
    await flushPromises()
    expect(wrapper.text()).toContain('B 工单')
    phase = 'latest'
    await router.push('/repairs/1')
    await flushPromises()
    expect(refreshButton().attributes('disabled')).toBeDefined()
    if (outcome === 'success') oldTicket.succeed(ticket(11, '最初 A 工单', [dispatches[0]], [process(501, '最初 A 维修记录')]))
    else oldTicket.fail()
    await oldLoad
    await flushPromises()
    expect(refreshButton().attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('派工单 #1')
    expect(wrapper.text()).not.toContain('最初 A 工单')
    expect(wrapper.text()).not.toContain('最初 A 维修记录')
    expect(wrapper.text()).not.toContain('加载维修详情失败')
    latestTicket.succeed(ticket(11, '切回后的 A 工单', [{ ...dispatches[0], status: 'COMPLETED' }], [process(502, '当前 A 维修记录')]))
    await flushPromises()
    expect(refreshButton().attributes('disabled')).toBeUndefined()
    expect(wrapper.text()).toContain('切回后的 A 工单')
    expect(wrapper.text()).toContain('当前 A 维修记录')
    expect(wrapper.text()).not.toContain('最初 A 工单')
    expect(wrapper.text()).not.toContain('最初 A 维修记录')
  })

  it.each(['success', 'failure'] as const)('ignores the first single dispatch lookup %s during A → B → A', async outcome => {
    const firstLookup = controlledResponse()
    const latestLookup = controlledResponse()
    const reads: Array<string | undefined> = []
    let aLookups = 0
    apiClient.defaults.adapter = config => {
      if (config.url !== '/health') reads.push(config.url)
      if (config.url === '/dispatches/1') {
        return (++aLookups === 1 ? firstLookup : latestLookup).request(config)
      }
      if (config.url === '/dispatches/2') return Promise.resolve(response(config, dispatches[1]))
      return Promise.resolve(ordinaryResponse(config))
    }
    const { wrapper, router, store, reload, refreshButton } = await openDetail()
    store.myDispatches = []
    const oldLoad = reload()
    await flushPromises()
    expect(reads).toEqual(['/tickets/11', '/dispatches/1'])
    expect(refreshButton().attributes('disabled')).toBeDefined()
    await router.push('/repairs/2')
    await flushPromises()
    expect(wrapper.text()).toContain('B 工单')
    await router.push('/repairs/1')
    await flushPromises()
    expect(reads).toEqual(['/tickets/11', '/dispatches/1', '/dispatches/2', '/tickets/22', '/dispatches/1'])
    expect(wrapper.text()).toContain('正在加载维修任务（派工单 #1）')
    if (outcome === 'success') firstLookup.succeed({ ...dispatches[0], ticket_id: 99 })
    else firstLookup.fail()
    await oldLoad
    await flushPromises()
    expect(refreshButton().attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('正在加载维修任务（派工单 #1）')
    expect(wrapper.text()).not.toContain('未找到对应的派工记录')
    expect(wrapper.text()).not.toContain('加载维修详情失败')
    expect(reads).toEqual(['/tickets/11', '/dispatches/1', '/dispatches/2', '/tickets/22', '/dispatches/1'])
    latestLookup.succeed(dispatches[0])
    await flushPromises()
    expect(refreshButton().attributes('disabled')).toBeUndefined()
    expect(wrapper.text()).toContain('当前 A 工单')
    expect(reads).toEqual(['/tickets/11', '/dispatches/1', '/dispatches/2', '/tickets/22', '/dispatches/1', '/tickets/11'])
  })
})

describe('task186 repair material payload', () => {
  it('rejects a negative quantity without POST and submits zero in the exact payload after correction', async () => {
    const posts: Array<{ url: string | undefined; data: unknown }> = []
    let completed = false
    apiClient.defaults.adapter = config => {
      if (config.method === 'post') {
        posts.push({ url: config.url, data: typeof config.data === 'string' ? JSON.parse(config.data) : config.data })
        if (config.url !== '/dispatches/1/complete') throw new Error(`unexpected POST: ${config.url}`)
        completed = true
        return Promise.resolve(response(config, { dispatch: { ...dispatches[0], status: 'COMPLETED' }, ticket: { id: 11, status: 'PENDING_ACCEPTANCE' }, repair_process_id: 1, material_usage_ids: [1] }))
      }
      if (completed && config.url === '/dispatches') return Promise.resolve(response(config, page([{ ...dispatches[0], status: 'COMPLETED' }])))
      if (completed && config.url === '/tickets/11') return Promise.resolve(response(config, { ...ticket(11, '当前 A 工单', [{ ...dispatches[0], status: 'COMPLETED' }], [process(1, '更换驱动')]), status: 'PENDING_ACCEPTANCE' }))
      return Promise.resolve(ordinaryResponse(config))
    }
    const { wrapper } = await openDetail()
    vi.spyOn(Date.prototype, 'toISOString').mockReturnValue('2026-12-02T07:00:00.000Z')
    await prepareCompletion(wrapper)
    await wrapper.get('[data-testid="repair-material-add-btn"]').trigger('click')
    await wrapper.get('[data-testid="repair-material-name-0"]').setValue('  驱动器  ')
    const quantity = wrapper.get('[data-testid="repair-material-qty-0"]')
    expect(quantity.attributes('min')).toBe('0')
    const submit = wrapper.get('[data-testid="repair-complete-submit-btn"]')
    await quantity.setValue('-1')
    expect(wrapper.text()).toContain('耗材数量不能小于 0')
    expect(submit.attributes('disabled')).toBeDefined()
    await submit.trigger('click')
    await flushPromises()
    expect(posts).toEqual([])
    await quantity.setValue('0')
    expect(wrapper.text()).not.toContain('耗材数量不能小于 0')
    expect(submit.attributes('disabled')).toBeUndefined()
    await submit.trigger('click')
    await flushPromises()
    expect(posts).toEqual([{
      url: '/dispatches/1/complete',
      data: {
        electrical_safety_checked: true,
        safety_checklist: { power_isolated: true, voltage_verified_zero: true, insulation_intact: true, grounding_connected: true, ppe_worn: true },
        safety_note: '断电验电完成',
        arrived_at: '2026-12-02T07:00:00.000Z',
        root_cause: '驱动故障',
        repair_summary: '更换驱动',
        materials: [{ material_code: 'MAT-1', material_name: '驱动器', quantity: 0, unit: 'PCS' }],
      },
    }])
    expect(wrapper.text()).toContain('维修完工已提交')
  })

  it.each([
    { automaticIndex: 0, manualIndex: 1, collision: '  MAT-1  ' },
    { automaticIndex: 1, manualIndex: 0, collision: '  MAT-2  ' },
  ])('blocks automatic/manual collision with automatic row $automaticIndex, then posts the exact corrected payload', async ({ automaticIndex, manualIndex, collision }) => {
    const posts: Array<{ url: string | undefined; data: unknown; key: unknown }> = []
    let completed = false
    apiClient.defaults.adapter = config => {
      if (config.method === 'post') {
        posts.push({ url: config.url, data: typeof config.data === 'string' ? JSON.parse(config.data) : config.data, key: config.headers.get('Idempotency-Key') })
        if (config.url !== '/dispatches/1/complete') throw new Error(`unexpected POST: ${config.url}`)
        completed = true
        return Promise.resolve(response(config, { dispatch: { ...dispatches[0], status: 'COMPLETED' }, ticket: { id: 11, status: 'PENDING_ACCEPTANCE' }, repair_process_id: 1, material_usage_ids: [1, 2] }))
      }
      if (completed && config.url === '/dispatches') return Promise.resolve(response(config, page([{ ...dispatches[0], status: 'COMPLETED' }, dispatches[1]])))
      if (completed && config.url === '/tickets/11') return Promise.resolve(response(config, { ...ticket(11, '当前 A 工单', [{ ...dispatches[0], status: 'COMPLETED' }], [process(1, '更换驱动')]), status: 'PENDING_ACCEPTANCE' }))
      return Promise.resolve(ordinaryResponse(config))
    }
    const { wrapper } = await openDetail()
    vi.spyOn(Date.prototype, 'toISOString').mockReturnValue('2026-12-02T07:00:00.000Z')
    await prepareCompletion(wrapper)
    const submit = wrapper.get('[data-testid="repair-complete-submit-btn"]')
    expect(submit.attributes('disabled')).toBeUndefined()
    for (let index = 0; index < 2; index++) {
      await wrapper.get('[data-testid="repair-material-add-btn"]').trigger('click')
      await wrapper.get(`[data-testid="repair-material-name-${index}"]`).setValue(index === automaticIndex ? '  自动材料  ' : '  手填材料  ')
      await wrapper.get(`[data-testid="repair-material-qty-${index}"]`).setValue(index === automaticIndex ? '1.5' : '2')
    }
    await wrapper.get(`[data-testid="repair-material-code-${automaticIndex}"]`).setValue('   ')
    await wrapper.get(`[data-testid="repair-material-code-${manualIndex}"]`).setValue(collision)
    expect(wrapper.text()).toContain('耗材编码（包括自动生成编码）不能重复')
    expect(submit.attributes('disabled')).toBeDefined()
    await submit.trigger('click')
    await flushPromises()
    expect(posts).toEqual([])
    await wrapper.get(`[data-testid="repair-material-code-${manualIndex}"]`).setValue('  CUSTOM-9  ')
    expect(wrapper.text()).not.toContain('耗材编码（包括自动生成编码）不能重复')
    expect(submit.attributes('disabled')).toBeUndefined()
    await submit.trigger('click')
    await flushPromises()
    expect(posts).toHaveLength(1)
    expect(posts[0].url).toBe('/dispatches/1/complete')
    expect(posts[0].key).toEqual(expect.stringMatching(/^[A-Za-z0-9_-]{8,128}$/))
    expect(posts[0].data).toEqual({
      electrical_safety_checked: true,
      safety_checklist: { power_isolated: true, voltage_verified_zero: true, insulation_intact: true, grounding_connected: true, ppe_worn: true },
      safety_note: '断电验电完成',
      arrived_at: '2026-12-02T07:00:00.000Z',
      root_cause: '驱动故障',
      repair_summary: '更换驱动',
      materials: [0, 1].map(index => index === automaticIndex
        ? { material_code: `MAT-${index + 1}`, material_name: '自动材料', quantity: 1.5, unit: 'PCS' }
        : { material_code: 'CUSTOM-9', material_name: '手填材料', quantity: 2, unit: 'PCS' }),
    })
    expect(wrapper.text()).toContain('维修完工已提交')
  })
})
