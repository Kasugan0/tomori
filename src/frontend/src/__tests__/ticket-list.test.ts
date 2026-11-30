import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import TicketListView from '@/views/tickets/TicketListView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useErrorBannerStore } from '@/stores/errorBanner'

const originalAdapter = apiClient.defaults.adapter
afterEach(() => { apiClient.defaults.adapter = originalAdapter; useErrorBannerStore(pinia).clear(); vi.unstubAllGlobals() })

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
    const wrapper = mount(TicketListView, { global: { plugins: [pinia, router], stubs: {
      ElSelect: true, ElOption: true, ElTag: { template: '<span><slot /></span>' },
      ElPagination: { emits: ['current-change', 'size-change'], template: '<div><button @click="$emit(\u0027current-change\u0027, 2)">下一页</button><button @click="$emit(\u0027size-change\u0027, 10)">每页十条</button></div>' },
    } } })
    await flushPromises()
    expect(requests[0]).toMatchObject({ priority: 'P2', is_sla_overdue: true })
    expect(wrapper.get('[data-testid="workorder-row-T-7"]').text()).toContain('已超时')
    await wrapper.findAll('button').find(button => button.text() === '下一页')!.trigger('click')
    await flushPromises()
    expect(requests.at(-1)).toMatchObject({ page: 2, page_size: 20 })
    await wrapper.findAll('button').find(button => button.text() === '每页十条')!.trigger('click')
    await flushPromises()
    expect(requests.at(-1)).toMatchObject({ page: 1, page_size: 10 })
    await wrapper.get('[data-testid="workorder-row-T-7"] button').trigger('click')
    await flushPromises()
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
    const wrapper = mount(TicketListView, { global: { plugins: [pinia, router], stubs: { ElSelect: { props: ['modelValue'], emits: ['update:modelValue', 'change'], template: '<select :value="modelValue" @change="e => { $emit(\u0027update:modelValue\u0027, e.target.value); $emit(\u0027change\u0027, e.target.value) }"><slot /></select>' }, ElOption: { props: ['value', 'label'], template: '<option :value="value">{{ label }}</option>' }, ElPagination: true, ElTag: true } } })
    await flushPromises()
    expect(requests[0]).toMatchObject({ status: 'PENDING_DISPATCH', is_sla_overdue: false, keyword: 'road', page: 1 })
    expect(wrapper.get('[data-testid="workorder-row-T-7"]').text()).toContain('T-7')
    await wrapper.get('select[placeholder="全部状态"]').setValue('IN_REPAIR')
    await wrapper.get('select[placeholder="全部优先级"]').setValue('P1')
    await wrapper.get('select[placeholder="全部 SLA 状态"]').setValue('true')
    await wrapper.get('input[placeholder="搜索工单号 / 标题 / 点位"]').setValue(' 灯杆 ')
    await wrapper.findAll('button').find(button => button.text() === '查询')!.trigger('click')
    await flushPromises()
    expect(requests.at(-1)).toMatchObject({ status: 'IN_REPAIR', priority: 'P1', is_sla_overdue: true, keyword: '灯杆', page: 1 })
    await wrapper.findAll('button').find(button => button.text() === '重置')!.trigger('click')
    await flushPromises()
    expect(requests.at(-1)).toMatchObject({ status: undefined, is_sla_overdue: undefined, keyword: undefined, page: 1 })
    apiClient.defaults.adapter = async config => {
      const response: AxiosResponse = { data: { error: { code: 'SERVER_ERROR', message: '工单查询失败' } }, status: 500, statusText: 'Error', headers: new AxiosHeaders(), config }
      throw new AxiosError('failed', undefined, config, undefined, response)
    }
    await wrapper.get('input[placeholder="搜索工单号 / 标题 / 点位"]').setValue('桥头')
    await wrapper.findAll('button').find(button => button.text() === '查询')!.trigger('click')
    await flushPromises()
    expect(useErrorBannerStore(pinia).banner?.code).toBe('SERVER_ERROR')
    expect(wrapper.get('[data-testid="workorder-row-T-7"]').text()).toContain('T-7')
    await wrapper.get('[data-testid="workorder-row-T-7"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/tickets/7')
    wrapper.unmount()
  })
})
