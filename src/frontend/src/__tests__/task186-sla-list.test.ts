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
    ]
    apiClient.defaults.adapter = async config => ({ data: { items, total: 2, page: 1, page_size: 20 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config })
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/tickets', component: TicketListView }] })
    await router.push('/tickets')
    await router.isReady()
    const wrapper = mount(TicketListView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()

    const response = wrapper.get('[data-testid="workorder-row-T-1"]')
    const repair = wrapper.get('[data-testid="workorder-row-T-2"]')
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
})
