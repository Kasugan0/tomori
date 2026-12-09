import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ArcoVue from '@arco-design/web-vue'
import { flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import RepairWorkbenchView from '@/views/repair/RepairWorkbenchView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useDispatchesStore } from '@/stores/dispatches'

const originalAdapter = apiClient.defaults.adapter
const rows = [
  { id: 1, ticket_id: 101, ticket_no: 'T-101', status: 'ACCEPTED', ticket_priority: 'P3', accept_deadline_at: '2099-01-02T00:00:00Z', repair_deadline_at: '2099-01-03T00:00:00Z', dispatched_at: '2026-01-01T00:00:00Z' },
  { id: 2, ticket_id: 102, ticket_no: 'T-102', status: 'PENDING_ACCEPT', ticket_priority: 'P1', accept_deadline_at: '2020-01-01T00:00:00Z', repair_deadline_at: '2020-01-02T00:00:00Z', dispatched_at: '2026-01-01T00:00:00Z' },
  { id: 3, ticket_id: 103, ticket_no: 'T-103', status: 'COMPLETED', ticket_priority: 'P2', accept_deadline_at: '2020-01-01T00:00:00Z', repair_deadline_at: '2020-01-02T00:00:00Z', dispatched_at: '2026-01-01T00:00:00Z' },
]

const now = new Date('2026-01-02T00:00:00Z')
const cleanups: Array<() => void> = []

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(now)
  useDispatchesStore(pinia).$patch({ myDispatches: [], total: 0, loading: false })
  useErrorBannerStore(pinia).clear()
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
})
afterEach(() => {
  try {
    for (const cleanup of cleanups.splice(0).reverse()) cleanup()
  } finally {
    apiClient.defaults.adapter = originalAdapter
    useDispatchesStore(pinia).$patch({ myDispatches: [], total: 0, loading: false })
    useErrorBannerStore(pinia).clear()
    vi.useRealTimers()
    vi.unstubAllGlobals()
  }
})

function requestIdentity(config: InternalAxiosRequestConfig) {
  return { method: config.method, url: config.url, params: config.params }
}

const listRequest = { method: 'get', url: '/dispatches', params: { page: 1, page_size: 100 } }

async function openWorkbench(items = rows) {
  const requests = vi.fn(async (config: InternalAxiosRequestConfig) => ({
    data: { items, total: items.length, page: 1, page_size: 100 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config,
  }))
  apiClient.defaults.adapter = requests
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/repairs', component: RepairWorkbenchView },
    { path: '/repairs/:dispatchId', component: { template: '<div>详情</div>' } },
  ] })
  await router.push('/repairs')
  await router.isReady()
  const host = document.createElement('div')
  document.body.appendChild(host)
  const mounted: { unmount?: () => void } = {}
  cleanups.push(() => {
    try {
      mounted.unmount?.()
    } finally {
      host.remove()
    }
  })
  const wrapper = mount(RepairWorkbenchView, { attachTo: host, global: { plugins: [pinia, router, ArcoVue] } })
  mounted.unmount = () => wrapper.unmount()
  await flushPromises()
  expect(requests.mock.calls.map(([config]) => requestIdentity(config))).toEqual([listRequest])
  expect(useDispatchesStore(pinia).loading).toBe(false)
  return { wrapper, router, requests }
}

describe('repair workbench', () => {
  it('moves tab focus and selected panel with arrow, home and end keys', async () => {
    const { wrapper } = await openWorkbench()
    const list = wrapper.get('[role="tablist"]')
    expect(wrapper.findAll('[role="tab"]')).toHaveLength(4)
    for (const [key, target, row] of [['ArrowRight', 'PENDING_ACCEPT', 'repair-row-2'], ['ArrowLeft', 'ALL', 'repair-row-1'], ['End', 'COMPLETED', 'repair-row-3'], ['Home', 'ALL', 'repair-row-1']] as const) {
      await list.trigger('keydown', { key })
      await flushPromises()
      const tab = wrapper.get(`#workbench-tab-${target}`)
      expect(tab.attributes('aria-selected')).toBe('true')
      expect(wrapper.findAll('[role="tab"][tabindex="0"]')).toHaveLength(1)
      expect(document.activeElement).toBe(tab.element)
      expect(wrapper.get('[role="tabpanel"]').attributes('aria-labelledby')).toBe(`workbench-tab-${target}`)
      expect(wrapper.find(`[data-testid="${row}"]`).exists()).toBe(true)
    }
  })

  it('flags an expired acceptance deadline even when the repair deadline is later', async () => {
    const pending = { ...rows[1], accept_deadline_at: '2020-01-01T00:00:00Z', repair_deadline_at: '2099-01-01T00:00:00Z', point_code: 'P-2', point_name: '桥头灯', region_name: '东区', ticket_fault_type: 'LAMP_OUT' }
    const { wrapper } = await openWorkbench([pending])
    const row = wrapper.get('[data-testid="repair-row-2"]')
    expect(row.text()).toContain('已超时')
    expect(row.text()).toContain('P-2')
    expect(row.text()).toContain('桥头灯')
    expect(row.text()).toContain('东区')
    expect(row.text()).toContain('下一步：核对任务并接单')
  })

  it.each([
    ['2026-01-01T23:59:59.999Z', true],
    ['2026-01-02T00:00:00.000Z', false],
    ['2026-01-02T00:00:00.001Z', false],
  ] as const)('compares acceptance deadline %s with the fixed clock', async (acceptDeadline, overdue) => {
    const pending = { ...rows[1], accept_deadline_at: acceptDeadline, repair_deadline_at: '2099-01-01T00:00:00Z' }
    const { wrapper } = await openWorkbench([pending])
    const row = wrapper.get('[data-testid="repair-row-2"]')
    expect(row.text().includes('已超时')).toBe(overdue)
    expect(row.classes().includes('is-overdue-card')).toBe(overdue)
  })

  it('retains existing work while reporting a failed refresh', async () => {
    useErrorBannerStore(pinia).clear()
    const { wrapper } = await openWorkbench()
    const failedRequests = vi.fn(async (config: InternalAxiosRequestConfig) => {
      const response: AxiosResponse = { data: { error: { code: 'SERVER_ERROR', message: '刷新维修待办失败' } }, status: 500, statusText: 'Error', headers: new AxiosHeaders(), config }
      throw new AxiosError('failed', undefined, config, undefined, response)
    })
    apiClient.defaults.adapter = failedRequests
    await wrapper.findAll('button').find(button => button.text() === '刷新待办')!.trigger('click')
    await flushPromises()
    expect(failedRequests.mock.calls.map(([config]) => requestIdentity(config))).toEqual([listRequest])
    expect(useErrorBannerStore(pinia).banner?.code).toBe('SERVER_ERROR')
    expect(useDispatchesStore(pinia).loading).toBe(false)
    expect(useDispatchesStore(pinia).myDispatches).toEqual(rows)
    expect(wrapper.findAll('button').find(button => button.text() === '刷新待办')!.attributes('disabled')).toBeUndefined()
    expect(wrapper.findAll('.dispatch-card')).toHaveLength(3)
    expect(wrapper.get('[data-testid="repair-row-2"]').text()).toContain('T-102')
  })

  it('orders equal priority dispatches by their effective deadline', async () => {
    const items = [
      { ...rows[0], id: 4, ticket_no: 'T-104', ticket_priority: 'P2', repair_deadline_at: '2099-02-01T00:00:00Z' },
      { ...rows[0], id: 5, ticket_no: 'T-105', ticket_priority: 'P2', repair_deadline_at: '2099-01-01T00:00:00Z' },
      { ...rows[0], id: 6, ticket_no: 'T-106', ticket_priority: 'P2', repair_deadline_at: '2099-01-15T00:00:00Z' },
      { ...rows[0], id: 7, ticket_no: 'T-107', ticket_priority: 'P2', repair_deadline_at: 'invalid-date' },
    ]
    const { wrapper } = await openWorkbench(items)
    expect(wrapper.findAll('.dispatch-card').map(row => row.attributes('data-testid'))).toEqual(['repair-row-5', 'repair-row-6', 'repair-row-4', 'repair-row-7'])
  })

  it('sorts by priority, filters by status, and opens the selected dispatch', async () => {
    const { wrapper, router, requests } = await openWorkbench()
    expect(wrapper.findAll('.dispatch-card').map(row => row.attributes('data-testid'))).toEqual(['repair-row-2', 'repair-row-3', 'repair-row-1'])
    expect(wrapper.get('[data-testid="repair-row-2"]').text()).toContain('已超时')
    expect(wrapper.get('[data-testid="repair-row-3"]').text()).not.toContain('已超时')
    await wrapper.findAll('[role="tab"]')[1].trigger('click')
    expect(wrapper.findAll('.dispatch-card').map(row => row.attributes('data-testid'))).toEqual(['repair-row-2'])
    await wrapper.findAll('[role="tab"]')[2].trigger('click')
    expect(wrapper.findAll('.dispatch-card').map(row => row.attributes('data-testid'))).toEqual(['repair-row-1'])
    await wrapper.findAll('[role="tab"]')[3].trigger('click')
    expect(wrapper.findAll('.dispatch-card').map(row => row.attributes('data-testid'))).toEqual(['repair-row-3'])
    await wrapper.findAll('[role="tab"]')[1].trigger('click')
    await wrapper.get('[data-testid="repair-row-2"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/repairs/2')
    expect(requests.mock.calls.map(([config]) => requestIdentity(config))).toEqual([listRequest])
  })

  it('sorts and counts all pages while limiting concurrent requests', async () => {
    const items = Array.from({ length: 601 }, (_, index) => ({
      ...rows[0], id: index + 1, ticket_id: index + 101, ticket_no: `T-${index + 1}`,
      status: index % 2 === 0 ? 'ACCEPTED' : 'COMPLETED', ticket_priority: 'P3',
    }))
    items[600] = { ...items[600], status: 'PENDING_ACCEPT', ticket_priority: 'P1' }
    const pending = new Map<number, () => void>()
    let active = 0
    let maxActive = 0
    apiClient.defaults.adapter = config => new Promise(resolve => {
      const page = Number(config.params.page)
      active++
      maxActive = Math.max(maxActive, active)
      const finish = () => {
        active--
        resolve({ data: { items: items.slice((page - 1) * 100, page * 100), total: items.length, page, page_size: 100 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config })
      }
      if (page === 1) finish()
      else pending.set(page, finish)
    })
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/repairs', component: RepairWorkbenchView }] })
    await router.push('/repairs')
    await router.isReady()
    const wrapper = mount(RepairWorkbenchView, { global: { plugins: [pinia, router, ArcoVue] } })
    cleanups.push(() => wrapper.unmount())
    await flushPromises()
    expect([...pending.keys()]).toEqual([2, 3, 4, 5, 6])
    pending.get(6)!()
    await flushPromises()
    expect(pending.has(7)).toBe(true)
    for (const page of [7, 5, 4, 3, 2]) pending.get(page)!()
    await flushPromises()
    expect(maxActive).toBe(5)
    expect(wrapper.findAll('.dispatch-card')).toHaveLength(601)
    expect(wrapper.findAll('.dispatch-card')[0].attributes('data-testid')).toBe('repair-row-601')
    expect(wrapper.findAll('[role="tab"]').map(tab => tab.text())).toEqual(['全部派工 (601)', '待接单 (1)', '维修中 (300)', '已完工 (300)'])
    await wrapper.findAll('[role="tab"]')[1].trigger('click')
    expect(wrapper.findAll('.dispatch-card').map(row => row.attributes('data-testid'))).toEqual(['repair-row-601'])
  })

  it('renders the empty state after a successful empty response', async () => {
    const { wrapper } = await openWorkbench([])
    expect(wrapper.text()).toContain('当前分类暂无派工单')
    expect(wrapper.findAll('.dispatch-card')).toHaveLength(0)
  })
})
