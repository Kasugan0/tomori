import { afterEach, describe, expect, it, vi } from 'vitest'
import ArcoVue from '@arco-design/web-vue'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import TicketListView from '@/views/tickets/TicketListView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useTicketsStore } from '@/stores/tickets'
import { useAuthStore } from '@/stores/auth'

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
  it('rolls back a failed page and ignores an older response after recovery', async () => {
    vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
    const pending: Array<{ page: number; resolve: () => void; reject: () => void }> = []
    apiClient.defaults.adapter = config => new Promise((resolve, reject) => {
      const page = Number(config.params.page)
      pending.push({
        page,
        resolve: () => resolve({ data: { items: [{ id: page, ticket_no: `T-${page}`, title: '工单', status: 'IN_REPAIR', priority: 'P2', fault_type: 'LAMP_OUT', created_at: '2026-01-01', is_sla_overdue: false, rework_count: 0 }], total: 60, page, page_size: config.params.page_size }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }),
        reject: () => reject(new AxiosError('failed', undefined, config)),
      })
    })
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/tickets', component: TicketListView }] })
    await router.push('/tickets')
    await router.isReady()
    const wrapper = mount(TicketListView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    pending[0]!.resolve()
    await flushPromises()
    const store = useTicketsStore(pinia)
    const page = (number: number) => wrapper.findAll('li.arco-pagination-item').find(item => item.text() === String(number))!
    await page(2).trigger('click')
    await flushPromises()
    expect(pending.at(-1)!.page).toBe(2)
    pending.at(-1)!.reject()
    await flushPromises()
    expect(page(1).classes()).toContain('arco-pagination-item-active')
    expect(store.filters.page).toBe(1)
    expect(store.total).toBe(60)
    expect(wrapper.find('[data-testid="workorder-row-T-1"]').exists()).toBe(true)
    await page(2).trigger('click')
    await flushPromises()
    const older = pending.at(-1)!
    await page(3).trigger('click')
    await flushPromises()
    pending.at(-1)!.resolve()
    await flushPromises()
    older.resolve()
    await flushPromises()
    expect(page(3).classes()).toContain('arco-pagination-item-active')
    expect(store.filters.page).toBe(3)
    expect(store.total).toBe(60)
    expect(wrapper.find('[data-testid="workorder-row-T-3"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="workorder-row-T-2"]').exists()).toBe(false)
  })

  it('recovers a page beyond the new total without committing failed or stale recovery', async () => {
    vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
    const pending: Array<{ page: number; resolve: (total: number, ticket: string) => void; reject: () => void }> = []
    apiClient.defaults.adapter = config => new Promise((resolve, reject) => {
      const page = Number(config.params.page)
      pending.push({
        page,
        resolve: (total, ticket) => resolve({ data: { items: ticket ? [{ id: page, ticket_no: ticket, title: '工单', status: 'IN_REPAIR', priority: 'P2', fault_type: 'LAMP_OUT', created_at: '2026-01-01', is_sla_overdue: false, rework_count: 0 }] : [], total, page, page_size: config.params.page_size }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }),
        reject: () => reject(new AxiosError('failed', undefined, config)),
      })
    })
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/tickets', component: TicketListView }] })
    await router.push('/tickets')
    await router.isReady()
    const wrapper = mount(TicketListView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    pending.at(-1)!.resolve(60, 'FIRST')
    await flushPromises()
    const page = (number: number) => wrapper.findAll('li.arco-pagination-item').find(item => item.text() === String(number))!
    const refresh = () => wrapper.findAll('button').find(button => button.text() === '刷新列表')!
    const store = useTicketsStore(pinia)
    await page(3).trigger('click')
    await flushPromises()
    pending.at(-1)!.resolve(60, 'PAGE3')
    await flushPromises()
    await refresh().trigger('click')
    await flushPromises()
    pending.at(-1)!.resolve(30, '')
    await flushPromises()
    expect(pending.at(-1)!.page).toBe(2)
    expect(store.filters.page).toBe(3)
    expect(store.total).toBe(60)
    expect(store.list.map(ticket => ticket.ticket_no)).toEqual(['PAGE3'])
    expect(store.loadingList).toBe(true)
    expect(page(3).classes()).toContain('arco-pagination-item-active')
    expect(wrapper.get('.mobile-card-list').text()).toContain('加载中...')
    expect(wrapper.find('[data-testid="workorder-row-PAGE3"]').exists()).toBe(false)
    pending.at(-1)!.resolve(30, 'PAGE2')
    await flushPromises()
    expect(store.filters.page).toBe(2)
    expect(store.total).toBe(30)
    expect(store.loadingList).toBe(false)
    expect(page(2).classes()).toContain('arco-pagination-item-active')
    expect(wrapper.find('[data-testid="workorder-row-PAGE2"]').exists()).toBe(true)
    await refresh().trigger('click')
    await flushPromises()
    pending.at(-1)!.resolve(5, '')
    await flushPromises()
    expect(pending.at(-1)!.page).toBe(1)
    pending.at(-1)!.reject()
    await flushPromises()
    expect(store.filters.page).toBe(2)
    expect(store.total).toBe(30)
    expect(store.loadingList).toBe(false)
    expect(page(2).classes()).toContain('arco-pagination-item-active')
    expect(wrapper.find('[data-testid="workorder-row-PAGE2"]').exists()).toBe(true)
    expect(useErrorBannerStore(pinia).banner).toMatchObject({ httpStatus: 503, code: 'SERVICE_UNAVAILABLE' })
    useErrorBannerStore(pinia).clear()
    await refresh().trigger('click')
    await flushPromises()
    pending.at(-1)!.resolve(5, '')
    await flushPromises()
    const staleRecovery = pending.at(-1)!
    expect(staleRecovery.page).toBe(1)
    await page(1).trigger('click')
    await flushPromises()
    pending.at(-1)!.resolve(10, 'NEW')
    await flushPromises()
    staleRecovery.resolve(5, 'STALE')
    await flushPromises()
    expect(store.filters.page).toBe(1)
    expect(store.total).toBe(10)
    expect(page(1).classes()).toContain('arco-pagination-item-active')
    expect(wrapper.find('[data-testid="workorder-row-NEW"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="workorder-row-STALE"]').exists()).toBe(false)
  })

  it('preserves newer input and ignores stale failures and responses after unmount or session change', async () => {
    vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
    const pending: Array<{ resolve: () => void; reject: () => void }> = []
    apiClient.defaults.adapter = config => new Promise((resolve, reject) => {
      pending.push({
        resolve: () => resolve({ data: { items: [{ id: 1, ticket_no: 'T-1', title: '工单', status: 'IN_REPAIR', priority: 'P2', fault_type: 'LAMP_OUT', created_at: '2026-01-01', is_sla_overdue: false, rework_count: 0 }], total: 60, page: config.params.page, page_size: config.params.page_size }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }),
        reject: () => reject(new AxiosError('failed', undefined, config)),
      })
    })
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/tickets', component: TicketListView }] })
    await router.push('/tickets')
    await router.isReady()
    const mountView = () => mount(TicketListView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue] } })
    const wrapper = mountView()
    await flushPromises()
    pending.at(-1)!.resolve()
    await flushPromises()
    const input = wrapper.get('input[placeholder="搜索工单号 / 标题 / 点位"]')
    const search = wrapper.findAll('button').find(button => button.text() === '查询')!
    await input.setValue('首次')
    await search.trigger('click')
    await flushPromises()
    await input.setValue('新草稿')
    pending.at(-1)!.reject()
    await flushPromises()
    expect((input.element as HTMLInputElement).value).toBe('新草稿')
    expect(useTicketsStore(pinia).filters.keyword).toBeUndefined()
    useErrorBannerStore(pinia).clear()
    await search.trigger('click')
    await flushPromises()
    const stale = pending.at(-1)!
    await input.setValue('最新')
    await search.trigger('click')
    await flushPromises()
    pending.at(-1)!.resolve()
    await flushPromises()
    stale.reject()
    await flushPromises()
    expect(useErrorBannerStore(pinia).banner).toBeNull()
    expect(useTicketsStore(pinia).filters.keyword).toBe('最新')
    await search.trigger('click')
    await flushPromises()
    const afterUnmount = pending.at(-1)!
    wrapper.unmount()
    const store = useTicketsStore(pinia)
    const beforeUnmount = { list: store.list, total: store.total, filters: store.filters }
    afterUnmount.resolve()
    await flushPromises()
    expect(store.list).toEqual(beforeUnmount.list)
    expect(store.total).toBe(beforeUnmount.total)
    expect(store.filters).toEqual(beforeUnmount.filters)
    expect(store.loadingList).toBe(false)
    const next = mountView()
    await flushPromises()
    const beforeSession = pending.at(-1)!
    useAuthStore(pinia).clearSession()
    beforeSession.resolve()
    await flushPromises()
    expect(store.list).toEqual([])
    expect(store.total).toBe(0)
    expect(store.filters).toEqual({ page: 1, page_size: 20 })
    expect(store.loadingList).toBe(false)
    next.unmount()
  })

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
    expect(wrapper.get('[data-testid="workorder-row-T-7"]').text()).toContain('SLA 已标记超时')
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
    await choose(wrapper, 'SLA 超时标记', '已标记超时')
    expect(requests).toHaveLength(++count)
    expect(requests.at(-1)).toMatchObject({ is_sla_overdue: true })
    const overdue = wrapper.findAll('label').find(label => label.text().startsWith('SLA 超时标记'))!
    await overdue.get('.arco-select-view-clear-btn').trigger('click')
    await flushPromises()
    expect(requests).toHaveLength(++count)
    expect(requests.at(-1)).toMatchObject({ is_sla_overdue: undefined })
    document.body.dispatchEvent(new MouseEvent('mousedown', { bubbles: true }))
    await flushPromises()
    await choose(wrapper, 'SLA 超时标记', '未标记超时')
    expect(requests).toHaveLength(++count)
    expect(requests.at(-1)).toMatchObject({ is_sla_overdue: false })
    await choose(wrapper, 'SLA 超时标记', '已标记超时')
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
    expect((wrapper.get('input[placeholder="搜索工单号 / 标题 / 点位"]').element as HTMLInputElement).value).toBe('')
    expect(useTicketsStore(pinia).filters.keyword).toBeUndefined()
    expect(wrapper.get('[data-testid="workorder-row-T-7"]').text()).toContain('T-7')
    const push = vi.spyOn(router, 'push')
    await wrapper.get('[data-testid="workorder-row-T-7"]').trigger('click')
    await flushPromises()
    expect(push).toHaveBeenCalledTimes(1)
    expect(router.currentRoute.value.path).toBe('/tickets/7')
    wrapper.unmount()
  })
})
