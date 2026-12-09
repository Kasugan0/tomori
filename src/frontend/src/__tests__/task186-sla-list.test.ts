import { afterEach, describe, expect, it, vi } from 'vitest'
import ArcoVue from '@arco-design/web-vue'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { AxiosHeaders } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import TicketListView from '@/views/tickets/TicketListView.vue'
import { apiClient } from '@/shared/api'
import { formatDateTime } from '@/shared/format'
import { pinia } from '@/stores/pinia'

const originalAdapter = apiClient.defaults.adapter
enableAutoUnmount(afterEach)
afterEach(() => {
  apiClient.defaults.adapter = originalAdapter
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('工单列表 SLA 阶段', () => {
  it.each([true, false])('按各自截止时间显示对应阶段的超时（desktop=%s）', async desktop => {
    vi.stubGlobal('matchMedia', () => ({ matches: desktop, addEventListener() {}, removeEventListener() {} }))
    vi.spyOn(Date, 'now').mockReturnValue(new Date('2026-01-01T12:00:00Z').getTime())
    const base = {
      title: '路灯故障', status: 'PENDING_DISPATCH', priority: 'P2', fault_type: 'LAMP_OUT',
      created_at: '2026-01-01T00:00:00Z', is_sla_overdue: true, rework_count: 0,
      response_deadline_at: '2026-01-01T11:45:00Z', repair_deadline_at: '2026-01-01T10:30:00Z',
    }
    const items = [
      { ...base, id: 1, ticket_no: 'T-1', overdue_stage: 'RESPONSE' },
      { ...base, id: 2, ticket_no: 'T-2', overdue_stage: 'REPAIR' },
      { ...base, id: 3, ticket_no: 'T-3', overdue_stage: 'REPAIR', repair_deadline_at: null },
    ]
    apiClient.defaults.adapter = async config => ({ data: { items, total: items.length, page: 1, page_size: 20 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config })
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/tickets', component: TicketListView }] })
    await router.push('/tickets')
    await router.isReady()
    const wrapper = mount(TicketListView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()

    const response = wrapper.get('[data-testid="workorder-row-T-1"]')
    const repair = wrapper.get('[data-testid="workorder-row-T-2"]')
    const withoutDeadline = wrapper.get('[data-testid="workorder-row-T-3"]')
    expect(response.text()).toContain('SLA 已标记超时（响应）')
    expect(repair.text()).toContain('SLA 已标记超时（维修）')
    expect(withoutDeadline.text()).toContain('SLA 已标记超时（维修）')
    expect(withoutDeadline.text()).not.toMatch(/已超时 \d|截止时间已过/)
    expect(response.findAll('.overdue-sub').map(item => item.text())).toContain('已超时 15 分钟')
    expect(response.text()).not.toContain('已超时 1 小时 30 分')
    expect(repair.findAll('.overdue-sub').map(item => item.text())).toContain('已超时 1 小时 30 分')
    expect(repair.text()).not.toContain('已超时 15 分钟')
    if (desktop) {
      expect(response.findAll('td').find(cell => cell.text().includes('已超时 15 分钟'))?.text()).toContain(formatDateTime(base.response_deadline_at))
      expect(repair.findAll('td').find(cell => cell.text().includes('已超时 1 小时 30 分'))?.text()).toContain(formatDateTime(base.repair_deadline_at))
    } else {
      expect(response.find('.mobile-card-meta').text()).toContain('已超时 15 分钟')
      expect(repair.find('.mobile-card-meta').text()).toContain('已超时 1 小时 30 分')
    }
  })

  it.each([true, false])('keeps passed deadlines separate from the unmarked filter (desktop=%s)', async desktop => {
    vi.stubGlobal('matchMedia', () => ({ matches: desktop, addEventListener() {}, removeEventListener() {} }))
    const now = '2026-01-01T12:00:00Z'
    vi.spyOn(Date, 'now').mockReturnValue(new Date(now).getTime())
    const base = {
      title: '路灯故障', status: 'PENDING_DISPATCH', priority: 'P2', fault_type: 'LAMP_OUT',
      created_at: '2026-01-01T00:00:00Z', is_sla_overdue: false, overdue_stage: null, rework_count: 0,
      response_deadline_at: '2026-01-01T11:45:00Z', repair_deadline_at: '2026-01-01T10:30:00Z',
    }
    const requests: unknown[] = []
    let scanned = false
    apiClient.defaults.adapter = async config => {
      const params = config.params as { is_sla_overdue?: boolean }
      requests.push({ method: config.method, url: config.url, filter: params.is_sla_overdue })
      const items = [
        { ...base, id: 1, ticket_no: 'T-1', is_sla_overdue: scanned, overdue_stage: scanned ? 'REPAIR' : null },
        { ...base, id: 2, ticket_no: 'T-2', repair_deadline_at: null },
        { ...base, id: 3, ticket_no: 'T-3', status: 'CLOSED' },
      ].filter(item => item.is_sla_overdue === params.is_sla_overdue)
      return { data: { items, total: items.length, page: 1, page_size: 20 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/tickets', component: TicketListView }] })
    await router.push('/tickets?is_sla_overdue=false')
    await router.isReady()
    const wrapper = mount(TicketListView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()

    expect(wrapper.text()).toContain('未标记超时')
    const twoDeadlines = wrapper.get('[data-testid="workorder-row-T-1"]')
    expect(twoDeadlines.text()).toContain('维修截止时间已过')
    expect(twoDeadlines.text()).not.toContain('响应截止时间已过')
    expect(twoDeadlines.text()).not.toContain('已标记超时')
    expect(twoDeadlines.classes()).not.toContain('is-overdue')
    expect(wrapper.get('[data-testid="workorder-row-T-2"]').text()).toContain('响应截止时间已过')
    expect(wrapper.get('[data-testid="workorder-row-T-3"]').text()).not.toContain('截止时间已过')

    scanned = true
    await wrapper.findAll('button').find(button => button.text() === '刷新列表')!.trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="workorder-row-T-1"]').exists()).toBe(false)
    expect(requests).toEqual([
      { method: 'get', url: '/tickets', filter: false },
      { method: 'get', url: '/tickets', filter: false },
    ])
  })
})
