import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import NotificationCenterView from '@/views/notifications/NotificationCenterView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'

const originalAdapter = apiClient.defaults.adapter
beforeEach(() => { useAuthStore(pinia).clearSession() })
afterEach(() => { apiClient.defaults.adapter = originalAdapter })

describe('notification center', () => {
  it('loads the selected page of the dead-letter queue for an administrator', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'ADMIN'
    const pages: number[] = []
    apiClient.defaults.adapter = async config => {
      const isDead = config.url === '/notifications/dead-letters'
      const page = Number(config.params.page)
      if (isDead) pages.push(page)
      const items = isDead ? [{ id: page === 2 ? 18 : 17, title: `失败消息第${page}页`, body: '处理失败', event_type: 'DISPATCHED', is_read: false, created_at: '2026-01-01', attempt_count: 3, max_attempts: 3 }] : []
      return { data: { items, total: isDead ? 31 : 0, page, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/notifications', component: NotificationCenterView }] })
    await router.push('/notifications?tab=dead-letters')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router], stubs: {
      ElSelect: true, ElOption: true, ElTag: true,
      ElPagination: { emits: ['update:currentPage', 'current-change'], template: '<button @click="$emit(\u0027update:currentPage\u0027, 2); $emit(\u0027current-change\u0027, 2)">下一页</button>' },
    } } })
    await flushPromises()
    expect(wrapper.get('[data-testid="notification-row-17"]').text()).toContain('失败消息第1页')
    await wrapper.findAll('button').find(button => button.text() === '下一页')!.trigger('click')
    await flushPromises()
    expect(pages).toEqual([1, 2])
    expect(wrapper.get('[data-testid="notification-row-18"]').text()).toContain('失败消息第2页')
    expect(wrapper.find('[data-testid="notification-row-17"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('opens the technician workbench when a notification has no dispatch ID', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'TECHNICIAN'
    apiClient.defaults.adapter = async config => ({ data: { items: [{ id: 4, title: '任务通知', body: '查看待办', event_type: 'DISPATCHED', is_read: true, related_ticket_id: 5, related_dispatch_id: null, created_at: '2026-01-01' }], total: 1, page: 1, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config })
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/notifications', component: NotificationCenterView }, { path: '/repairs', component: { template: '<div />' } }] })
    await router.push('/notifications')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router], stubs: { ElSelect: true, ElOption: true, ElTag: true, ElPagination: true } } })
    await flushPromises()
    const row = wrapper.get('[data-testid="notification-row-4"]')
    expect(row.text()).toContain('查看我的待办')
    await row.get('button').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/repairs')
    wrapper.unmount()
  })

  it('preserves a dead letter when retrying delivery fails', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'ADMIN'
    apiClient.defaults.adapter = async config => {
      if (config.url === '/notifications/17/retry') {
        const response: AxiosResponse = { data: { error: { code: 'SERVICE_UNAVAILABLE', message: '暂无法重试' } }, status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(), config }
        throw new AxiosError('failed', undefined, config, undefined, response)
      }
      const items = config.url === '/notifications/dead-letters' ? [{ id: 17, title: '投递失败', body: '失败消息', event_type: 'DISPATCHED', is_read: false, related_ticket_id: 5, created_at: '2026-01-01', attempt_count: 3, max_attempts: 3, last_error: '连接失败' }] : []
      return { data: { items, total: items.length, page: 1, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/notifications', component: NotificationCenterView }, { path: '/tickets/:ticketId', component: { template: '<div />' } }] })
    await router.push('/notifications?tab=dead-letters')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router], stubs: { ElSelect: true, ElOption: true, ElTag: true, ElPagination: true } } })
    await flushPromises()
    await wrapper.get('[data-testid="notification-retry-btn"]').trigger('click')
    await flushPromises()
    expect(useErrorBannerStore(pinia).banner).toMatchObject({ httpStatus: 503, code: 'SERVICE_UNAVAILABLE' })
    expect(wrapper.get('[data-testid="notification-row-17"]').text()).toContain('连接失败')
    expect(wrapper.get('[data-testid="notification-retry-btn"]').attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('keeps an unread message actionable when marking it read fails', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'INSPECTOR'
    apiClient.defaults.adapter = async config => {
      if (config.method === 'post') {
        const response: AxiosResponse = { data: { error: { code: 'SERVER_ERROR', message: '读取状态保存失败' } }, status: 500, statusText: 'Error', headers: new AxiosHeaders(), config }
        throw new AxiosError('failed', undefined, config, undefined, response)
      }
      return { data: { items: [{ id: 3, title: '待验收', body: '请查看', event_type: 'READY', is_read: false, related_ticket_id: null, created_at: '2026-01-01' }], total: 1, page: 1, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/notifications', component: NotificationCenterView }] })
    await router.push('/notifications')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router], stubs: { ElSelect: true, ElOption: true, ElTag: true, ElPagination: true } } })
    await flushPromises()
    const markRead = wrapper.get('[data-testid="notification-row-3"] button')
    await markRead.trigger('click')
    await flushPromises()
    expect(useErrorBannerStore(pinia).banner?.code).toBe('SERVER_ERROR')
    expect(markRead.attributes('disabled')).toBeUndefined()
    expect(wrapper.get('[data-testid="notification-row-3"]').classes()).toContain('is-unread')
    wrapper.unmount()
  })

  it('filters unread messages by event and paginates the result', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'INSPECTOR'
    const queries: Array<Record<string, unknown>> = []
    apiClient.defaults.adapter = async config => {
      queries.push({ ...config.params })
      return { data: { items: [], total: 31, page: config.params.page, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/notifications', component: NotificationCenterView }] })
    await router.push('/notifications')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router], stubs: {
      ElSelect: { props: ['modelValue'], emits: ['update:modelValue', 'change'], template: '<select :value="modelValue" @change="e => { $emit(\u0027update:modelValue\u0027, e.target.value); $emit(\u0027change\u0027, e.target.value) }"><slot /></select>' },
      ElOption: { props: ['value', 'label'], template: '<option :value="value">{{ label }}</option>' }, ElTag: true,
      ElPagination: { emits: ['current-change'], template: '<button @click="$emit(\u0027current-change\u0027, 2)">下一页</button>' },
    } } })
    await flushPromises()
    await wrapper.get('select[aria-label="阅读状态"]').setValue('unread')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ is_read: false, page: 1 })
    await wrapper.get('input[placeholder^="事件类型"]').setValue(' TICKET_DISPATCHED ')
    await wrapper.findAll('button').find(button => button.text() === '筛选')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ is_read: false, event_type: 'TICKET_DISPATCHED', page: 1 })
    await wrapper.get('input[placeholder^="事件类型"]').setValue('TICKET_ACCEPTED')
    await wrapper.get('input[placeholder^="事件类型"]').trigger('keyup.enter')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ is_read: false, event_type: 'TICKET_ACCEPTED', page: 1 })
    await wrapper.findAll('button').find(button => button.text() === '下一页')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ page: 2, event_type: 'TICKET_ACCEPTED' })
    wrapper.unmount()
  })

  it('marks an unread notification and reloads the list', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'INSPECTOR'
    let read = false
    const requests: string[] = []
    apiClient.defaults.adapter = async config => {
      requests.push(`${config.method} ${config.url}`)
      if (config.url === '/notifications/3/read') read = true
      const item = { id: 3, title: '待验收', body: '请查看', event_type: 'READY', is_read: read, related_ticket_id: 5, created_at: '2026-01-01' }
      return { data: config.method === 'post' ? item : { items: [item], total: 1, page: 1, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/notifications', component: NotificationCenterView },
      { path: '/tickets/:ticketId', component: { template: '<div />' } },
    ] })
    await router.push('/notifications')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router], stubs: { ElSelect: true, ElOption: true, ElTag: true, ElPagination: true } } })
    await flushPromises()
    expect(wrapper.get('[data-testid="notification-row-3"]').classes()).toContain('is-unread')
    await wrapper.findAll('button').find(button => button.text() === '标记已读')!.trigger('click')
    await flushPromises()
    expect(requests).toContain('post /notifications/3/read')
    expect(requests.filter(request => request === 'get /notifications')).toHaveLength(2)
    expect(wrapper.get('[data-testid="notification-row-3"]').classes()).not.toContain('is-unread')
    expect(wrapper.text()).not.toContain('标记已读')
    await wrapper.findAll('button').find(button => button.text().includes('查看工单'))!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/tickets/5')
    wrapper.unmount()
  })

  it('lets an administrator retry and acknowledge a dead letter', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'ADMIN'
    const requests: string[] = []
    const dead = { id: 17, title: '投递失败', body: '失败消息', event_type: 'DISPATCHED', is_read: false, related_ticket_id: 5, created_at: '2026-01-01', attempt_count: 3, max_attempts: 3, last_error: '连接失败' }
    apiClient.defaults.adapter = async config => {
      requests.push(`${config.method} ${config.url}`)
      const items = config.url === '/notifications/dead-letters' ? [dead] : []
      return { data: { items, total: items.length, page: 1, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/notifications', component: NotificationCenterView },
      { path: '/tickets/:ticketId', component: { template: '<div />' } },
    ] })
    await router.push('/notifications?tab=dead-letters')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router], stubs: { ElSelect: true, ElOption: true, ElTag: true, ElPagination: true } } })
    await flushPromises()
    expect(wrapper.get('[data-testid="notification-row-17"]').text()).toContain('连接失败')
    await wrapper.get('[data-testid="notification-retry-btn"]').trigger('click')
    await flushPromises()
    expect(requests).toContain('post /notifications/17/retry')
    await wrapper.get('[data-testid="notification-acknowledge-btn"]').trigger('click')
    await flushPromises()
    expect(requests).toContain('post /notifications/17/acknowledge')
    expect(requests.filter(request => request === 'get /notifications/dead-letters')).toHaveLength(3)
    await wrapper.findAll('button').find(button => button.text().startsWith('我的通知'))!.trigger('click')
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text().startsWith('死信队列'))!.trigger('click')
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '查看工单 #5')!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/tickets/5')
    wrapper.unmount()
  })

  it('sends technicians to their dispatch rather than an inaccessible ticket', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'TECHNICIAN'
    const seen: string[] = []
    apiClient.defaults.adapter = async config => {
      seen.push(config.url ?? '')
      return { data: { items: [{ id: 3, title: '派工', body: '处理任务', event_type: 'DISPATCHED', is_read: true, related_ticket_id: 5, related_dispatch_id: 9, created_at: '2026-01-01' }], total: 1, page: 1, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/notifications', component: NotificationCenterView },
      { path: '/repairs/:dispatchId', component: { template: '<div />' } },
    ] })
    await router.push('/notifications')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router], stubs: { ElSelect: true, ElOption: true, ElTag: true, ElPagination: true } } })
    await flushPromises()
    expect(seen).toEqual(['/notifications'])
    expect(wrapper.text()).not.toContain('死信队列')
    const row = wrapper.get('[data-testid="notification-row-3"]')
    expect(row.text()).toContain('查看派工 #9')
    await row.get('button').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/repairs/9')
    wrapper.unmount()
  })
})
