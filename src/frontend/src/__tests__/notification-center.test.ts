import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ArcoVue from '@arco-design/web-vue'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import NotificationCenterView from '@/views/notifications/NotificationCenterView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'

const originalAdapter = apiClient.defaults.adapter
enableAutoUnmount(afterEach)
beforeEach(() => { vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true })); useAuthStore(pinia).clearSession() })
afterEach(() => { useAuthStore(pinia).clearSession(); useErrorBannerStore(pinia).clear(); apiClient.defaults.adapter = originalAdapter; vi.unstubAllGlobals() })

describe('notification center', () => {
  it('associates the real reading filter input and requests the selected unread state', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'INSPECTOR'
    const queries: Array<Record<string, unknown>> = []
    apiClient.defaults.adapter = async config => {
      if (config.url === '/notifications') queries.push({ ...config.params })
      return { data: { items: [], total: 0, page: 1, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/notifications', component: NotificationCenterView }] })
    await router.push('/notifications')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    const label = wrapper.findAll('label').find(item => item.text().includes('阅读状态'))!
    expect(label).toBeDefined()
    expect(Array.from((label.get('input').element as HTMLInputElement).labels ?? [])).toContain(label.element)
    await label.get('.arco-select').trigger('click')
    await flushPromises()
    const option = Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option')).find(item => item.textContent?.trim() === '仅未读' && !item.closest('[style*="display: none"]'))
    expect(option).toBeDefined()
    option!.click()
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ is_read: false, page: 1 })
    wrapper.unmount()
  })

  it('exposes selected tabs and moves selection and focus with navigation keys', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'ADMIN'
    apiClient.defaults.adapter = async config => ({ data: { items: [], total: 0, page: 1, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config })
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/notifications', component: NotificationCenterView }] })
    await router.push('/notifications')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    const mine = wrapper.get('#notification-tab-mine')
    const dead = wrapper.get('#notification-tab-dead_letters')
    expect(wrapper.findAll('[role="tablist"]')).toHaveLength(1)
    expect(wrapper.findAll('[role="tab"]')).toHaveLength(2)
    expect(mine.element.tagName).toBe('BUTTON')
    expect(mine.attributes('aria-selected')).toBe('true')
    expect(dead.attributes('tabindex')).toBe('-1')
    for (const [key, target] of [['ArrowRight', dead], ['ArrowLeft', mine], ['End', dead], ['Home', mine]] as const) {
      await wrapper.get('[role="tablist"]').trigger('keydown', { key })
      await flushPromises()
      expect(target.attributes('aria-selected')).toBe('true')
      expect(wrapper.findAll('[role="tab"][tabindex="0"]')).toHaveLength(1)
      expect(document.activeElement).toBe(target.element)
      expect(wrapper.get('[role="tabpanel"]').attributes('aria-labelledby')).toBe(target.attributes('id'))
    }
    await dead.trigger('click')
    expect(dead.attributes('aria-selected')).toBe('true')
    expect(wrapper.text()).toContain('暂无死信任务')
    wrapper.unmount()
  })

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
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router, ArcoVue], stubs: {
      APagination: { emits: ['update:current', 'change'], template: '<button @click="$emit(\u0027update:current\u0027, 2); $emit(\u0027change\u0027, 2)">下一页</button>' },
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
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router, ArcoVue] } })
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
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    await wrapper.get('[data-testid="notification-retry-btn"]').trigger('click')
    await flushPromises()
    expect(useErrorBannerStore(pinia).banner).toMatchObject({ httpStatus: 503, code: 'SERVICE_UNAVAILABLE' })
    expect(wrapper.get('[data-testid="notification-row-17"]').text()).toContain('连接失败')
    expect(wrapper.get('[data-testid="notification-retry-btn"]').attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it.each([
    ['retry', 'PENDING'],
    ['acknowledge', 'SENT'],
  ] as const)('removes a resolved dead letter after %s even when the queue refresh fails', async (action, status) => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'ADMIN'
    const dead = { id: 17, title: '投递失败', body: '失败消息', event_type: 'DISPATCHED', status: 'DEAD_LETTER', is_read: false, created_at: '2026-01-01', attempt_count: 3, max_attempts: 3, last_error: '连接失败' }
    const other = { ...dead, id: 18 }
    const requests: string[] = []
    let queueReads = 0
    apiClient.defaults.adapter = async config => {
      requests.push(`${config.method} ${config.url}`)
      const response = { status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
      if (config.method === 'post' && config.url === `/notifications/17/${action}`) {
        return { ...response, data: { ...dead, status } }
      }
      const isQueue = config.url === '/notifications/dead-letters'
      if (isQueue && ++queueReads === 2) {
        const failure: AxiosResponse = { ...response, status: 500, data: { error: { code: 'INTERNAL_ERROR', message: '死信队列刷新失败' } } }
        throw new AxiosError('failed', undefined, config, undefined, failure)
      }
      const items = !isQueue ? [] : queueReads === 1 || action === 'retry' ? [dead, other] : [other]
      return { ...response, data: { items, total: items.length, page: 1, page_size: 30 } }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/notifications', component: NotificationCenterView }] })
    await router.push('/notifications?tab=dead-letters')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()

    const row = '[data-testid="notification-row-17"]'
    await wrapper.get(`${row} [data-testid="notification-${action}-btn"]`).trigger('click')
    await flushPromises()
    expect(requests).toEqual([
      'get /notifications', 'get /notifications/dead-letters',
      `post /notifications/17/${action}`,
      'get /notifications', 'get /notifications/dead-letters',
    ])
    expect(useErrorBannerStore(pinia).banner).toMatchObject({ httpStatus: 500, code: 'INTERNAL_ERROR' })
    expect(wrapper.find(row).exists()).toBe(false)
    expect(wrapper.get('#notification-tab-dead_letters').text()).toMatch(/^死信队列\D*1\D*$/)
    expect(wrapper.get('[data-testid="notification-row-18"] [data-testid="notification-retry-btn"]').attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('死信队列需要刷新')

    await wrapper.findAll('button').find(button => button.text() === '刷新')!.trigger('click')
    await flushPromises()
    expect(wrapper.find(row).exists()).toBe(action === 'retry')
    expect(wrapper.get('#notification-tab-dead_letters').text()).toMatch(action === 'retry' ? /^死信队列\D*2\D*$/ : /^死信队列\D*1\D*$/)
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
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router, ArcoVue] } })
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
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router, ArcoVue], stubs: {
      ASelect: { props: ['modelValue'], emits: ['update:modelValue', 'change'], template: '<select :value="modelValue" @change="e => { $emit(\u0027update:modelValue\u0027, e.target.value); $emit(\u0027change\u0027, e.target.value) }"><slot /></select>' },
      AOption: { props: ['value'], template: '<option :value="value"><slot /></option>' },
      APagination: { emits: ['update:current', 'change'], template: '<button @click="$emit(\u0027update:current\u0027, 2); $emit(\u0027change\u0027, 2)">下一页</button>' },
    } } })
    await flushPromises()
    await wrapper.findAll('label').find(item => item.text().includes('阅读状态'))!.get('select').setValue('unread')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ is_read: false, page: 1 })
    await wrapper.get('input[placeholder^="事件类型"]').setValue(' TICKET_DISPATCHED ')
    await wrapper.findAll('button').find(button => button.text() === '筛选')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ is_read: false, event_type: 'TICKET_DISPATCHED', page: 1 })
    await wrapper.get('input[placeholder^="事件类型"]').setValue('TICKET_ACCEPTED')
    await wrapper.findAll('button').find(button => button.text() === '下一页')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ page: 2, event_type: 'TICKET_DISPATCHED' })
    await wrapper.get('input[placeholder^="事件类型"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ is_read: false, event_type: 'TICKET_ACCEPTED', page: 1 })
    await wrapper.findAll('button').find(button => button.text() === '下一页')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ page: 2, event_type: 'TICKET_ACCEPTED' })
    wrapper.unmount()
  })

  it.each(['mine', 'dead_letters'] as const)('keeps the displayed %s page after a failed page request and recovers', async tab => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'ADMIN'
    let failPage = true
    const endpoint = tab === 'mine' ? '/notifications' : '/notifications/dead-letters'
    apiClient.defaults.adapter = async config => {
      const page = Number(config.params.page)
      if (config.url === endpoint && page === 2 && failPage) throw new Error('page failed')
      const item = { id: page, title: `第${page}页`, body: '', event_type: 'READY', is_read: true, created_at: '2026-01-01', attempt_count: 3, max_attempts: 3 }
      return { data: { items: config.url === endpoint ? [item] : [], total: config.url === endpoint ? 31 : 0, page, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/notifications', component: NotificationCenterView }] })
    await router.push(tab === 'mine' ? '/notifications' : '/notifications?tab=dead-letters')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router, ArcoVue], stubs: {
      APagination: { props: ['current'], emits: ['change'], template: '<button @click="$emit(\u0027change\u0027, 2)">页码 {{ current }}</button>' },
    } } })
    await flushPromises()
    await wrapper.get('.pagination-wrap button').trigger('click')
    await flushPromises()
    expect(wrapper.get('.pagination-wrap button').text()).toBe('页码 1')
    expect(wrapper.text()).toContain('第1页')
    failPage = false
    await wrapper.get('.pagination-wrap button').trigger('click')
    await flushPromises()
    expect(wrapper.get('.pagination-wrap button').text()).toBe('页码 2')
    expect(wrapper.text()).toContain('第2页')
  })

  it.each(['mine', 'dead_letters'] as const)('keeps the %s snapshot when correcting an out-of-range page fails', async tab => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'ADMIN'
    const endpoint = tab === 'mine' ? '/notifications' : '/notifications/dead-letters'
    let correcting = false
    let failCorrection = true
    apiClient.defaults.adapter = async config => {
      const page = Number(config.params.page)
      if (config.url === endpoint && correcting && page === 1 && failCorrection) throw new Error('correction failed')
      const item = { id: page, title: `原第${page}页`, body: '', event_type: 'READY', is_read: true, created_at: '2026-01-01', attempt_count: 3, max_attempts: 3 }
      const total = config.url === endpoint ? (correcting ? 1 : 31) : 0
      return { data: { items: config.url === endpoint ? [item] : [], total, page, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/notifications', component: NotificationCenterView }] })
    await router.push(tab === 'mine' ? '/notifications' : '/notifications?tab=dead-letters')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router, ArcoVue], stubs: {
      APagination: { props: ['current'], emits: ['change'], template: '<button @click="$emit(\u0027change\u0027, 2)">页码 {{ current }}</button>' },
    } } })
    await flushPromises()
    await wrapper.get('.pagination-wrap button').trigger('click')
    await flushPromises()
    correcting = true
    await wrapper.findAll('button').find(button => button.text() === '刷新')!.trigger('click')
    await flushPromises()
    expect(wrapper.get('.pagination-wrap button').text()).toBe('页码 2')
    expect(wrapper.text()).toContain('原第2页')
    failCorrection = false
    await wrapper.findAll('button').find(button => button.text() === '刷新')!.trigger('click')
    await flushPromises()
    expect(wrapper.find('.pagination-wrap').exists()).toBe(false)
    expect(wrapper.text()).toContain('原第1页')
  })

  it('retains the applied filter and page after a failed filter request', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'INSPECTOR'
    let failFilter = true
    const queries: Array<Record<string, unknown>> = []
    apiClient.defaults.adapter = async config => {
      queries.push({ ...config.params })
      if (config.params.event_type === 'NEW' && failFilter) throw new Error('filter failed')
      const page = Number(config.params.page)
      const title = config.params.event_type ?? `旧结果第${page}页`
      const item = { id: page, title, body: '', event_type: title, is_read: true, created_at: '2026-01-01' }
      return { data: { items: [item], total: 31, page, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/notifications', component: NotificationCenterView }] })
    await router.push('/notifications')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router, ArcoVue], stubs: {
      APagination: { props: ['current'], emits: ['change'], template: '<button @click="$emit(\u0027change\u0027, 2)">页码 {{ current }}</button>' },
    } } })
    await flushPromises()
    await wrapper.get('.pagination-wrap button').trigger('click')
    await flushPromises()
    await wrapper.get('input[placeholder^="事件类型"]').setValue('NEW')
    await wrapper.findAll('button').find(button => button.text() === '筛选')!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('旧结果第2页')
    expect(wrapper.text()).toContain('筛选条件尚未应用')
    expect(wrapper.get('.pagination-wrap button').text()).toBe('页码 2')
    await wrapper.findAll('button').find(button => button.text() === '刷新')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ page: 2, event_type: undefined })
    failFilter = false
    await wrapper.findAll('button').find(button => button.text() === '筛选')!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('NEW')
    expect(wrapper.text()).not.toContain('筛选条件尚未应用')
    expect(wrapper.get('.pagination-wrap button').text()).toBe('页码 1')
  })

  it('does not let a read operation refresh replace a newer filter request', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'INSPECTOR'
    let finishRead!: () => void
    let finishFilter!: () => void
    let read = false
    let firstFilter = true
    apiClient.defaults.adapter = async config => {
      if (config.url === '/notifications/1/read') {
        await new Promise<void>(resolve => { finishRead = resolve })
        read = true
        return { data: {}, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
      }
      const snapshotRead = read
      if (config.params.event_type === 'NEW' && firstFilter) {
        firstFilter = false
        await new Promise<void>(resolve => { finishFilter = resolve })
      }
      const title = config.params.event_type ?? '初始通知'
      return { data: { items: [{ id: 1, title, body: '', event_type: title, is_read: snapshotRead, created_at: '2026-01-01' }], total: 1, page: 1, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/notifications', component: NotificationCenterView }] })
    await router.push('/notifications')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '标记已读')!.trigger('click')
    await flushPromises()
    const input = wrapper.get('input[placeholder^="事件类型"]')
    await input.setValue('NEW')
    await input.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    finishRead()
    await flushPromises()
    finishFilter()
    await flushPromises()
    expect(wrapper.text()).toContain('NEW')
    expect(wrapper.text()).not.toContain('筛选条件尚未应用')
    expect(wrapper.get('[data-testid="notification-row-1"]').text()).toContain('已读')
    expect(wrapper.findAll('button').some(button => button.text() === '标记已读')).toBe(false)
  })

  it('blocks repeated read actions if the refresh after a successful write fails', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'INSPECTOR'
    let wrote = false
    apiClient.defaults.adapter = async config => {
      if (config.url === '/notifications/1/read') {
        wrote = true
        return { data: {}, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
      }
      if (wrote) throw new Error('refresh failed')
      return { data: { items: [{ id: 1, title: '通知', body: '', event_type: 'READY', is_read: false, created_at: '2026-01-01' }], total: 1, page: 1, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/notifications', component: NotificationCenterView }] })
    await router.push('/notifications')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '标记已读')!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('通知状态需要刷新')
    expect(wrapper.findAll('button').find(button => button.text() === '标记已读')!.attributes('disabled')).toBeDefined()
  })

  it('ignores an older success after the latest filter request fails', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'INSPECTOR'
    let resolveOld!: () => void
    apiClient.defaults.adapter = async config => {
      if (config.params.event_type === 'OLD') await new Promise<void>(resolve => { resolveOld = resolve })
      if (config.params.event_type === 'NEW') throw new Error('latest failed')
      const title = config.params.event_type ?? '初始结果'
      return { data: { items: [{ id: 1, title, body: '', event_type: title, is_read: true, created_at: '2026-01-01' }], total: 1, page: 1, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/notifications', component: NotificationCenterView }] })
    await router.push('/notifications')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    const input = wrapper.get('input[placeholder^="事件类型"]')
    await input.setValue('OLD')
    await input.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    await input.setValue('NEW')
    await input.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    resolveOld()
    await flushPromises()
    expect(wrapper.text()).toContain('初始结果')
    expect(wrapper.text()).not.toContain('OLD')
    expect(wrapper.text()).toContain('筛选条件尚未应用')
  })

  it('ignores an older filter response that arrives after the latest response', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'INSPECTOR'
    let resolveOld!: () => void
    apiClient.defaults.adapter = async config => {
      if (config.params.event_type === 'OLD') await new Promise<void>(resolve => { resolveOld = resolve })
      const event = config.params.event_type ?? 'INITIAL'
      const item = { id: event === 'OLD' ? 1 : 2, title: event, body: '', event_type: event, is_read: true, created_at: '2026-01-01' }
      return { data: { items: [item], total: 1, page: 1, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/notifications', component: NotificationCenterView }] })
    await router.push('/notifications')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    const input = wrapper.get('input[placeholder^="事件类型"]')
    await input.setValue('OLD')
    await input.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    await input.setValue('NEW')
    await input.trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(wrapper.text()).toContain('NEW')
    resolveOld()
    await flushPromises()
    expect(wrapper.text()).toContain('NEW')
    expect(wrapper.text()).not.toContain('OLD')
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
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router, ArcoVue] } })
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
    let deadLetters = [dead, { ...dead, id: 18, title: '另一条投递失败' }]
    apiClient.defaults.adapter = async config => {
      requests.push(`${config.method} ${config.url}`)
      const response = { status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
      if (config.method === 'post') {
        const target = deadLetters.find(item => config.url?.startsWith(`/notifications/${item.id}/`))!
        const status = config.url?.endsWith('/retry') ? 'PENDING' : 'SENT'
        deadLetters = deadLetters.filter(item => item.id !== target.id)
        return { ...response, data: { ...target, status } }
      }
      const items = config.url === '/notifications/dead-letters' ? deadLetters : []
      return { ...response, data: { items, total: items.length, page: 1, page_size: 30 } }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/notifications', component: NotificationCenterView },
      { path: '/tickets/:ticketId', component: { template: '<div />' } },
    ] })
    await router.push('/notifications?tab=dead-letters')
    await router.isReady()
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    expect(wrapper.get('[data-testid="notification-row-17"]').text()).toContain('连接失败')
    await wrapper.get('[data-testid="notification-row-17"] [data-testid="notification-retry-btn"]').trigger('click')
    await flushPromises()
    expect(requests).toContain('post /notifications/17/retry')
    expect(wrapper.find('[data-testid="notification-row-17"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="notification-row-18"]').exists()).toBe(true)
    await wrapper.get('[data-testid="notification-row-18"] [data-testid="notification-acknowledge-btn"]').trigger('click')
    await flushPromises()
    expect(requests).toContain('post /notifications/18/acknowledge')
    expect(wrapper.find('[data-testid="notification-row-18"]').exists()).toBe(false)
    expect(wrapper.text()).toContain('暂无死信任务')
    expect(requests.filter(request => request === 'get /notifications/dead-letters')).toHaveLength(3)
    await wrapper.findAll('[role="tab"]').find(button => button.text().startsWith('我的通知'))!.trigger('click')
    await flushPromises()
    await wrapper.findAll('[role="tab"]').find(button => button.text().startsWith('死信队列'))!.trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="notification-row-17"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="notification-row-18"]').exists()).toBe(false)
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
    const wrapper = mount(NotificationCenterView, { global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    expect(seen).toEqual(['/notifications'])
    expect(wrapper.text()).not.toContain('死信队列')
    expect(wrapper.findAll('[role="tab"]')).toHaveLength(1)
    expect(wrapper.get('[role="tab"]').attributes('aria-selected')).toBe('true')
    expect(wrapper.get('[role="tabpanel"]').attributes('aria-labelledby')).toBe('notification-tab-mine')
    const row = wrapper.get('[data-testid="notification-row-3"]')
    expect(row.text()).toContain('查看派工 #9')
    await row.get('button').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/repairs/9')
    wrapper.unmount()
  })
})
