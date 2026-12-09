import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ArcoVue from '@arco-design/web-vue'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import DashboardView from '@/views/admin/DashboardView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useErrorBannerStore } from '@/stores/errorBanner'

const originalAdapter = apiClient.defaults.adapter
enableAutoUnmount(afterEach)
beforeEach(() => vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true })))
afterEach(() => { apiClient.defaults.adapter = originalAdapter; vi.unstubAllGlobals() })

describe('administrator dashboard', () => {
  it('runs an SLA scan, reloads metrics and opens a recent ticket', async () => {
    const scanMethods: Array<string | undefined> = []
    let ticketRequests = 0
    apiClient.defaults.adapter = async config => {
      if (config.url === '/sla/scan') {
        scanMethods.push(config.method)
        return { data: { marked_overdue: 2, timeout_reassigned: 1, notifications_created: 3 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
      }
      if (config.url === '/tickets') ticketRequests++
      const items = config.url === '/tickets' && config.params?.page_size === 6 ? [{ id: 5, ticket_no: 'T-5', title: '路灯故障', fault_type: 'LAMP_OUT', priority: 'P2', status: 'AI_CANDIDATE_PENDING', is_sla_overdue: true, created_at: '2026-01-01' }] : []
      return { data: { items, total: items.length, page: 1, page_size: config.params?.page_size ?? 1 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/dashboard', component: DashboardView }, { path: '/tickets', component: { template: '<div />' } }, { path: '/tickets/:id', component: { template: '<div />' } }, { path: '/dispatch', component: { template: '<div />' } }, { path: '/notifications', component: { template: '<div />' } },
    ] })
    await router.push('/dashboard')
    await router.isReady()
    const wrapper = mount(DashboardView, { global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    expect(wrapper.text()).toContain('待确认后计算')
    expect(wrapper.text()).toContain('已超时')
    await wrapper.get('[data-testid="sla-scan-trigger-btn"]').trigger('click')
    await flushPromises()
    expect(scanMethods).toEqual(['post'])
    expect(ticketRequests).toBe(14)
    expect(wrapper.text()).toContain('标记超时 2 条')
    await wrapper.get('.scan-alert [aria-label="Close"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('.scan-alert').exists()).toBe(false)
    await wrapper.get('[data-testid="sla-scan-trigger-btn"]').trigger('click')
    await flushPromises()
    expect(scanMethods).toEqual(['post', 'post'])
    expect(wrapper.text()).toContain('标记超时 2 条')
    await wrapper.get('a[href="/tickets/5"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/tickets/5')
    wrapper.unmount()
  })

  it('hides metrics and recent tickets after a failed load or refresh', async () => {
    let fail = true
    apiClient.defaults.adapter = async config => {
      if (fail && config.url === '/rework-orders') throw new AxiosError('network error', undefined, config)
      const items = config.url === '/tickets' && config.params?.page_size === 6
        ? [{ id: 5, ticket_no: 'T-5', title: '路灯故障', fault_type: 'LAMP_OUT', priority: 'P2', status: 'IN_REPAIR', is_sla_overdue: false, created_at: '2026-01-01' }]
        : []
      return { data: { items, total: 7, page: 1, page_size: 1 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/dashboard', component: DashboardView },
      { path: '/dispatch', component: { template: '<div />' } },
      { path: '/tickets', component: { template: '<div />' } },
      { path: '/tickets/:id', component: { template: '<div />' } },
      { path: '/notifications', component: { template: '<div />' } },
    ] })
    await router.push('/dashboard')
    await router.isReady()
    const wrapper = mount(DashboardView, { global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    expect(wrapper.text()).toContain('看板数据加载失败')
    expect(wrapper.find('.summary-value').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('暂无工单记录')
    fail = false
    await wrapper.findAll('button').find(button => button.text() === '刷新')!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('T-5')
    expect(wrapper.get('.summary-value').text()).toBe('14')
    fail = true
    await wrapper.findAll('button').find(button => button.text() === '刷新')!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('看板数据加载失败')
    expect(wrapper.find('.summary-value').exists()).toBe(false)
    expect(wrapper.text()).not.toContain('T-5')
  })

  it('ignores late errors from an older failed batch after a successful refresh', async () => {
    let batch = 0
    let rejectLate!: () => void
    apiClient.defaults.adapter = async config => {
      if (config.url === '/rework-orders') batch++
      if (batch === 0 && config.params?.status === 'PENDING_DISPATCH') {
        return await new Promise((_resolve, reject) => {
          rejectLate = () => reject(new AxiosError('late failure', undefined, config, undefined, {
            data: {}, status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(), config,
          }))
        })
      }
      if (batch === 1 && config.url === '/rework-orders') {
        throw new AxiosError('first failure', undefined, config, undefined, {
          data: {}, status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(), config,
        })
      }
      return { data: { items: [], total: 2, page: 1, page_size: 1 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/dashboard', component: DashboardView },
      { path: '/dispatch', component: { template: '<div />' } },
      { path: '/tickets', component: { template: '<div />' } },
      { path: '/notifications', component: { template: '<div />' } },
    ] })
    await router.push('/dashboard')
    await router.isReady()
    const wrapper = mount(DashboardView, { global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    expect(wrapper.text()).toContain('看板数据加载失败')
    expect(useErrorBannerStore(pinia).banner).toBeNull()
    await wrapper.findAll('button').find(button => button.text() === '刷新')!.trigger('click')
    await flushPromises()
    expect(wrapper.get('.summary-value').text()).toBe('4')
    rejectLate()
    await flushPromises()
    expect(useErrorBannerStore(pinia).banner).toBeNull()
    expect(wrapper.get('.summary-value').text()).toBe('4')
  })

  it('calculates cards from separate ticket, rework and notification responses', async () => {
    const requests: string[] = []
    apiClient.defaults.adapter = async config => {
      requests.push(`${config.method} ${config.url}`)
      let total = 0
      if (config.url === '/rework-orders') total = 3
      if (config.url === '/notifications/dead-letters') total = 4
      if (config.url === '/tickets' && config.params?.status === 'PENDING_DISPATCH') total = 2
      if (config.url === '/tickets' && config.params?.is_sla_overdue) total = 6
      return { data: { items: [], total, page: 1, page_size: 1 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/dashboard', component: DashboardView },
      { path: '/dispatch', component: { template: '<div />' } },
      { path: '/tickets', component: { template: '<div />' } },
      { path: '/notifications', component: { template: '<div />' } },
    ] })
    await router.push('/dashboard')
    await router.isReady()
    const wrapper = mount(DashboardView, { global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    expect(requests.filter(request => request === 'get /tickets')).toHaveLength(7)
    expect(wrapper.get('[data-testid="dashboard-summary-card-pending_dispatch"] .summary-value').text()).toBe('5')
    expect(wrapper.get('[data-testid="dashboard-summary-card-sla_overdue"] .summary-value').text()).toBe('6')
    expect(wrapper.get('[data-testid="dashboard-summary-card-dead_letters"] .summary-value').text()).toBe('4')
    expect(wrapper.get('[data-testid="dashboard-summary-card-sla_overdue"]').attributes('href')).toBe('/tickets?is_sla_overdue=true')
    expect(wrapper.text()).toContain('暂无工单记录')
    wrapper.unmount()
  })
})
