import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ArcoVue from '@arco-design/web-vue'
import { AxiosHeaders } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import NotificationCenterView from '@/views/notifications/NotificationCenterView.vue'
import ScopeAuthorizationView from '@/views/admin/ScopeAuthorizationView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useMetadataStore } from '@/stores/metadata'

const originalAdapter = apiClient.defaults.adapter
const notification = (id: number) => ({ id, title: `通知${id}`, body: '消息', event_type: 'TEST', is_read: false, created_at: '2026-01-01' })
const paginationStub = { emits: ['update:current', 'change'], template: `<button @click="$emit('update:current', 2); $emit('change', 2)">下一页</button>` }

enableAutoUnmount(afterEach)
beforeEach(() => {
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  const auth = useAuthStore(pinia)
  auth.clearSession()
  auth.token = 'token'
  auth.roleCode = 'INSPECTOR'
  useMetadataStore(pinia).accounts = []
  useMetadataStore(pinia).regions = []
})
afterEach(() => {
  apiClient.defaults.adapter = originalAdapter
  useAuthStore(pinia).clearSession()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

async function openNotifications() {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/notifications', component: NotificationCenterView }] })
  await router.push('/notifications')
  await router.isReady()
  return mount(NotificationCenterView, { global: { plugins: [pinia, router, ArcoVue], stubs: { APagination: paginationStub } } })
}

describe('admin and notification list regressions', () => {
  it('keeps the newest notification result and loading state when requests finish out of order', async () => {
    const pending: Array<(items: ReturnType<typeof notification>[]) => void> = []
    apiClient.defaults.adapter = config => new Promise(resolve => {
      pending.push(items => resolve({ data: { items, total: items.length, page: 1, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }))
    })
    const wrapper = await openNotifications()
    await flushPromises()
    expect(pending).toHaveLength(1)
    await wrapper.get('input[placeholder^="事件类型"]').setValue('NEW')
    await wrapper.get('input[placeholder^="事件类型"]').trigger('keydown', { key: 'Enter' })
    await flushPromises()
    expect(pending).toHaveLength(2)
    pending[1]([notification(2)])
    await flushPromises()
    expect(wrapper.get('[data-testid="notification-row-2"]').text()).toContain('通知2')
    expect(wrapper.text()).not.toContain('加载中...')
    pending[0]([notification(1)])
    await flushPromises()
    expect(wrapper.find('[data-testid="notification-row-1"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="notification-row-2"]').exists()).toBe(true)
  })

  it('returns to the last available notification page after marking the last item read', async () => {
    const pages: number[] = []
    let marked = false
    apiClient.defaults.adapter = async config => {
      if (config.method === 'post') {
        marked = true
        return { data: {}, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
      }
      const page = Number(config.params.page)
      pages.push(page)
      const items = page === 2 ? (marked ? [] : [notification(31)]) : [notification(1)]
      return { data: { items, total: marked ? 30 : 31, page, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const wrapper = await openNotifications()
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '下一页')!.trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="notification-row-31"] button').trigger('click')
    await flushPromises()
    expect(pages).toEqual([1, 2, 2, 1])
    expect(wrapper.find('[data-testid="notification-row-1"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="notification-row-31"]').exists()).toBe(false)
  })

  it('labels an enabled authorization by its enabled state and shows its term', async () => {
    const queries: Array<Record<string, unknown>> = []
    apiClient.defaults.adapter = async config => {
      let data: unknown = []
      if (config.url === '/accounts') data = { items: [], total: 0, page: 1, page_size: 100 }
      if (config.url === '/scope-authorizations') {
        queries.push({ ...config.params })
        data = { items: [{ id: 4, account_id: 7, region_id: 1, scope_type: 'INSPECT', is_active: true, valid_from: '2020-01-01T00:00:00Z', valid_to: '2021-01-01T00:00:00Z' }], total: 1, page: 1, page_size: 20 }
      }
      return { data, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const wrapper = mount(ScopeAuthorizationView, { global: { plugins: [pinia, ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    expect(queries[0]).toMatchObject({ is_active: true })
    expect(wrapper.text()).toContain('启用状态')
    const row = wrapper.get('[data-testid="scope-row-7-1-INSPECT"]')
    expect(row.text()).toContain('已启用')
    expect(row.text()).toContain('止')
    expect(row.text()).not.toContain('长期有效')
  })
})
