import { afterEach, describe, expect, it, vi } from 'vitest'
import ArcoVue from '@arco-design/web-vue'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import TicketListView from '@/views/tickets/TicketListView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useErrorBannerStore } from '@/stores/errorBanner'

const originalAdapter = apiClient.defaults.adapter
enableAutoUnmount(afterEach)
afterEach(() => { apiClient.defaults.adapter = originalAdapter; useErrorBannerStore(pinia).clear(); vi.restoreAllMocks(); vi.unstubAllGlobals() })

async function choose(wrapper: ReturnType<typeof mount>, name: string, value: string) {
  const label = wrapper.findAll('label').find(item => item.find('span').exists() && item.get('span').text() === name)!
  expect(label).toBeDefined()
  expect(Array.from((label.get('input').element as HTMLInputElement).labels ?? [])).toContain(label.element)
  await label.get('.arco-select').trigger('click')
  await flushPromises()
  const option = Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option')).find(item => item.textContent?.trim() === value && !item.closest('[style*="display: none"]'))
  expect(option, `option=${value}; candidates=${Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option')).map(item => `${item.textContent?.trim()}:${item.closest('[style*="display: none"]') !== null}`).join('|')}`).toBeDefined()
  option!.click()
  await flushPromises()
}

describe('ticket list filters', () => {
  it('renders overdue mobile cards, searches, and changes pages and page size', async () => {
    const requests: Array<Record<string, unknown>> = []
    vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
    apiClient.defaults.adapter = async config => {
      requests.push({ ...config.params })
      return { data: { items: [{ id: 7, ticket_no: 'T-7', title: '损坏', status: 'IN_REPAIR', priority: 'P2', fault_type: 'LAMP_OUT', point_code: 'P-1', created_at: '2026-01-01', is_sla_overdue: true, rework_count: 1 }], total: 30, page: config.params.page, page_size: config.params.page_size }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/tickets', component: TicketListView }, { path: '/tickets/:ticketId', component: { template: '<div />' } }] })
    await router.push('/tickets?priority=P2&is_sla_overdue=true')
    await router.isReady()
    const wrapper = mount(TicketListView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    expect(requests[0]).toMatchObject({ priority: 'P2', is_sla_overdue: true })
    expect(wrapper.get('[data-testid="workorder-row-T-7"]').text()).toContain('已超时')
    expect(wrapper.findAll('[data-testid="workorder-row-T-7"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="workorder-row-T-7"]').classes()).toContain('workorder-mobile-card')
    let count = requests.length
    await wrapper.findAll('li.arco-pagination-item').find(item => item.text() === '2')!.trigger('click')
    await flushPromises()
    expect(requests).toHaveLength(count + 1)
    expect(requests.at(-1)).toMatchObject({ page: 2, page_size: 20 })
    count = requests.length
    await wrapper.get('.arco-pagination .arco-select').trigger('click')
    await flushPromises()
    const option = Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option')).find(item => item.textContent?.includes('10') && !item.closest('[style*="display: none"]'))
    expect(option).toBeDefined()
    option!.click()
    await flushPromises()
    expect(requests).toHaveLength(count + 1)
    expect(requests.at(-1)).toMatchObject({ page: 1, page_size: 10 })
    const push = vi.spyOn(router, 'push')
    await wrapper.get('[data-testid="workorder-row-T-7"] button').trigger('click')
    await flushPromises()
    expect(push).toHaveBeenCalledTimes(1)
    expect(router.currentRoute.value.path).toBe('/tickets/7')
    wrapper.unmount()
  })

  it('sends query filters as typed values, resets them, and opens the selected ticket', async () => {
    const requests: Array<Record<string, unknown>> = []
    vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener() {}, removeEventListener() {} }))
    apiClient.defaults.adapter = async config => {
      requests.push({ ...config.params })
      return { data: { items: [{ id: 7, ticket_no: 'T-7', title: '损坏', status: 'PENDING_DISPATCH', priority: 'P2', fault_type: 'LAMP_OUT', created_at: '2026-01-01', is_sla_overdue: false, rework_count: 0 }], total: 1, page: 1, page_size: 20 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/tickets', component: TicketListView },
      { path: '/tickets/:ticketId', component: { template: '<div />' } },
    ] })
    await router.push('/tickets?status=PENDING_DISPATCH&is_sla_overdue=false&keyword=road')
    await router.isReady()
    const wrapper = mount(TicketListView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    expect(requests[0]).toMatchObject({ status: 'PENDING_DISPATCH', is_sla_overdue: false, keyword: 'road', page: 1 })
    expect(wrapper.get('[data-testid="workorder-row-T-7"]').text()).toContain('T-7')
    expect(wrapper.findAll('[data-testid="workorder-row-T-7"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="workorder-row-T-7"]').element.tagName).toBe('TR')
    let count = requests.length
    await choose(wrapper, '工单状态', '维修中')
    expect(requests).toHaveLength(++count)
    expect(requests.at(-1)).toMatchObject({ status: 'IN_REPAIR' })
    await choose(wrapper, '优先级', 'P1 特急')
    expect(requests).toHaveLength(++count)
    await choose(wrapper, 'SLA 超时', '已超时')
    expect(requests).toHaveLength(++count)
    expect(requests.at(-1)).toMatchObject({ is_sla_overdue: true })
    const overdue = wrapper.findAll('label').find(label => label.text().startsWith('SLA 超时'))!
    await overdue.get('.arco-select-view-clear-btn').trigger('click')
    await flushPromises()
    expect(requests).toHaveLength(++count)
    expect(requests.at(-1)).toMatchObject({ is_sla_overdue: undefined })
    document.body.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
    await flushPromises()
    await choose(wrapper, 'SLA 超时', '未超时')
    expect(requests).toHaveLength(++count)
    expect(requests.at(-1)).toMatchObject({ is_sla_overdue: false })
    await choose(wrapper, 'SLA 超时', '已超时')
    await wrapper.get('input[placeholder="搜索工单号 / 标题 / 点位"]').setValue(' 灯杆 ')
    await wrapper.findAll('button').find(button => button.text() === '查询')!.trigger('click')
    await flushPromises()
    expect(requests.at(-1)).toMatchObject({ status: 'IN_REPAIR', priority: 'P1', is_sla_overdue: true, keyword: '灯杆', page: 1 })
    await wrapper.findAll('button').find(button => button.text() === '重置')!.trigger('click')
    await flushPromises()
    expect(requests.at(-1)).toMatchObject({ status: undefined, priority: undefined, is_sla_overdue: undefined, keyword: undefined, page: 1 })
    apiClient.defaults.adapter = async config => {
      const response: AxiosResponse = { data: { error: { code: 'SERVER_ERROR', message: '工单查询失败' } }, status: 500, statusText: 'Error', headers: new AxiosHeaders(), config }
      throw new AxiosError('failed', undefined, config, undefined, response)
    }
    await wrapper.get('input[placeholder="搜索工单号 / 标题 / 点位"]').setValue('桥头')
    await wrapper.findAll('button').find(button => button.text() === '查询')!.trigger('click')
    await flushPromises()
    expect(useErrorBannerStore(pinia).banner?.code).toBe('SERVER_ERROR')
    expect(wrapper.get('[data-testid="workorder-row-T-7"]').text()).toContain('T-7')
    const push = vi.spyOn(router, 'push')
    await wrapper.get('[data-testid="workorder-row-T-7"]').trigger('click')
    await flushPromises()
    expect(push).toHaveBeenCalledTimes(1)
    expect(router.currentRoute.value.path).toBe('/tickets/7')
    wrapper.unmount()
  })
})
