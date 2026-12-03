import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ArcoVue from '@arco-design/web-vue'
import { flushPromises, mount } from '@vue/test-utils'
import { AxiosHeaders, type InternalAxiosRequestConfig } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useDispatchesStore } from '@/stores/dispatches'
import RepairWorkbenchView from '@/views/repair/RepairWorkbenchView.vue'

const originalAdapter = apiClient.defaults.adapter
const items = [
  { id: 1, ticket_id: 101, status: 'PENDING_ACCEPT', ticket_status: 'DISPATCHED', accept_deadline_at: '2026-01-01T23:00:00Z', repair_deadline_at: '2026-01-02T01:00:00Z', dispatched_at: '2026-01-01T00:00:00Z' },
  { id: 2, ticket_id: 102, status: 'PENDING_ACCEPT', ticket_status: 'DISPATCHED', accept_deadline_at: '2026-01-02T01:00:00Z', repair_deadline_at: '2026-01-01T23:00:00Z', dispatched_at: '2026-01-01T00:00:00Z' },
  { id: 3, ticket_id: 103, status: 'ACCEPTED', ticket_status: 'IN_REPAIR', accept_deadline_at: '2026-01-01T22:00:00Z', repair_deadline_at: '2026-01-01T23:00:00Z', dispatched_at: '2026-01-01T00:00:00Z' },
  { id: 4, ticket_id: 104, status: 'ACCEPTED', ticket_status: 'IN_REPAIR', accept_deadline_at: '2026-01-01T22:00:00Z', repair_deadline_at: '2026-01-02T01:00:00Z', dispatched_at: '2026-01-01T00:00:00Z' },
  { id: 5, ticket_id: 105, status: 'COMPLETED', ticket_status: 'PENDING_ACCEPTANCE', accept_deadline_at: '2026-01-01T22:00:00Z', repair_deadline_at: '2026-01-01T23:00:00Z', dispatched_at: '2026-01-01T00:00:00Z' },
]

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(new Date('2026-01-02T00:00:00Z'))
  useDispatchesStore(pinia).$patch({ myDispatches: [], total: 0, loading: false })
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
})

afterEach(() => {
  apiClient.defaults.adapter = originalAdapter
  useDispatchesStore(pinia).$patch({ myDispatches: [], total: 0, loading: false })
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('repair workbench deadline display', () => {
  it('marks each deadline independently while retaining the overall overdue badge', async () => {
    apiClient.defaults.adapter = async (config: InternalAxiosRequestConfig) => ({
      data: { items, total: items.length, page: 1, page_size: 100 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config,
    })
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/repairs', component: RepairWorkbenchView }] })
    await router.push('/repairs')
    await router.isReady()
    const wrapper = mount(RepairWorkbenchView, { global: { plugins: [pinia, router, ArcoVue] } })
    try {
      await flushPromises()
      for (const [id, acceptOverdue, repairOverdue] of [
        [1, true, false],
        [2, false, true],
        [3, false, true],
        [4, false, false],
        [5, false, false],
      ] as const) {
        const row = wrapper.get(`[data-testid="repair-row-${id}"]`)
        const [accept, repair] = row.findAll('.dispatch-deadlines > div')
        expect(accept.classes().includes('overdue-text')).toBe(acceptOverdue)
        expect(repair.classes().includes('overdue-text')).toBe(repairOverdue)
        expect(accept.find('span').exists()).toBe(acceptOverdue)
        expect(repair.find('span').exists()).toBe(repairOverdue)
        if (acceptOverdue) expect(accept.text()).toContain('已超时 1 小时 0 分')
        if (repairOverdue) expect(repair.text()).toContain('已超时 1 小时 0 分')
        expect(row.classes().includes('is-overdue-card')).toBe(acceptOverdue || repairOverdue)
        expect(row.find('.dispatch-no-wrap').text().includes('已超时')).toBe(acceptOverdue || repairOverdue)
      }
    } finally {
      wrapper.unmount()
    }
  })
})
