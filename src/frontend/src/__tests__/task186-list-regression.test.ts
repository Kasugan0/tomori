import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ArcoVue from '@arco-design/web-vue'
import { AxiosError, AxiosHeaders, type InternalAxiosRequestConfig } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import AccountView from '@/views/admin/AccountAdminView.vue'
import PointView from '@/views/admin/LightingPointAdminView.vue'
import AssetView from '@/views/admin/FacilityAssetAdminView.vue'
import ScopeView from '@/views/admin/ScopeAuthorizationView.vue'
import AuditView from '@/views/admin/AuditLogView.vue'
import NotificationView from '@/views/notifications/NotificationCenterView.vue'
import { apiClient } from '@/shared/api'
import { setConfirmContext } from '@/shared/confirm'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useMetadataStore } from '@/stores/metadata'

const originalAdapter = apiClient.defaults.adapter
enableAutoUnmount(afterEach)
const response = (config: InternalAxiosRequestConfig, data: unknown) => ({ data, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config })
const page = (items: unknown[], total = items.length, pageNumber = 1, pageSize = 20) => ({ items, total, page: pageNumber, page_size: pageSize })
const account = (id: number) => ({ id, username: `user${id}`, full_name: `账号${id}`, role_code: 'INSPECTOR', skills: [], max_active_dispatch: 3, status: 'ACTIVE' })
const point = (id: number) => ({ id, point_code: `P${id}`, name: `点位${id}`, region_id: 1, road_name: '道路', road_level: 'BRANCH', lamp_count: 1, power_supply_type: 'GRID', status: 'IN_SERVICE' })
const asset = (id: number) => ({ id, asset_code: `A${id}`, name: `资产${id}`, lighting_point_id: 1, asset_type: 'LUMINAIRE', importance: 'NORMAL', status: 'IN_SERVICE' })
const scope = (id: number, validFrom = '2026-01-01T00:00:00Z') => ({ id, account_id: id, region_id: 1, scope_type: 'INSPECT', is_active: true, valid_from: validFrom, valid_to: null })
const log = (id: number) => ({ id, action: `ACTION_${id}`, created_at: '2026-01-01T00:00:00Z', response_status: 200, resource_type: 'TEST', request_id: `request-${id}` })
const notification = (id: number) => ({ id, title: `通知${id}`, body: '内容', event_type: 'READY', is_read: false, created_at: '2026-01-01T00:00:00Z', attempt_count: 3, max_attempts: 3 })

beforeEach(() => {
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  const auth = useAuthStore(pinia)
  auth.clearSession()
  auth.token = 'test-token'
  auth.roleCode = 'ADMIN'
  useErrorBannerStore(pinia).clear()
  const metadata = useMetadataStore(pinia)
  metadata.accounts = []
  metadata.regions = []
  metadata.points = []
})
afterEach(() => {
  apiClient.defaults.adapter = originalAdapter
  useAuthStore(pinia).clearSession()
  useErrorBannerStore(pinia).clear()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

const pagination = { emits: ['update:current', 'change'], template: '<div><button data-testid="next-page" @click="$emit(\'update:current\', 2); $emit(\'change\', 2)">下一页</button><button data-testid="repeat-page" @click="$emit(\'update:current\', 2); $emit(\'change\', 2); $emit(\'change\', 2)">连续请求</button></div>' }
const select = { props: ['modelValue'], emits: ['update:modelValue', 'change'], template: '<select :value="modelValue" @change="e => { $emit(\'update:modelValue\', e.target.value); $emit(\'change\', e.target.value) }"><slot /></select>' }
const option = { props: ['value'], template: '<option :value="value"><slot /></option>' }
async function open(component: typeof NotificationView, dead = false) {
  const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/test', component }] })
  await router.push(dead ? '/test?tab=dead-letters' : '/test')
  await router.isReady()
  const wrapper = mount(component, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false, APagination: pagination, ASelect: select, AOption: option } } })
  setConfirmContext(wrapper.vm.$.appContext)
  await flushPromises()
  return wrapper
}
function fallback(config: InternalAxiosRequestConfig) {
  if (config.url === '/roles' || config.url === '/regions') return response(config, [])
  return response(config, page([]))
}

const cases = [
  { name: '账号', component: AccountView, url: '/accounts', item: account, row: (id: number) => `[data-testid="account-row-${id}"]`, restart: '重置', busy: '[aria-labelledby="account-results-title"]' },
  { name: '点位', component: PointView, url: '/lighting-points', item: point, row: (id: number) => `[data-testid="point-row-P${id}"]`, restart: '重置', busy: '[aria-labelledby="point-results-title"]' },
  { name: '资产', component: AssetView, url: '/facility-assets', item: asset, row: (id: number) => `[data-testid="asset-row-${id}"]`, restart: '重置', busy: '[aria-labelledby="asset-results-title"]' },
  { name: '授权', component: ScopeView, url: '/scope-authorizations', item: scope, row: (id: number) => `[data-testid="scope-row-${id}-1-INSPECT"]`, restart: '重置', busy: '[aria-labelledby="scope-results-title"]' },
  { name: '审计', component: AuditView, url: '/audit-logs', item: log, row: () => '[data-testid="audit-log-row-0"]', restart: '重置', busy: '[aria-labelledby="audit-results-title"]' },
  { name: '通知', component: NotificationView, url: '/notifications', item: notification, row: (id: number) => `[data-testid="notification-row-${id}"]`, restart: '', busy: '' },
] as const

describe('列表请求时序', () => {
  it.each(cases)('$name: 旧响应不能覆盖新结果且旧完成不能结束新 loading', async ({ component, url, item, row, restart, busy }) => {
    const pending: Array<{ config: InternalAxiosRequestConfig, resolve: (value: ReturnType<typeof response>) => void }> = []
    apiClient.defaults.adapter = config => {
      if (config.url !== url) return Promise.resolve(fallback(config))
      return new Promise(resolve => pending.push({ config, resolve }))
    }
    const wrapper = await open(component)
    const restartLoad = async () => {
      if (restart) await wrapper.findAll('button').find(button => button.text() === restart)!.trigger('click')
      else await wrapper.get('select').setValue('unread')
      await flushPromises()
    }
    expect(pending).toHaveLength(1)
    await restartLoad()
    expect(pending).toHaveLength(2)
    expect(pending.map(request => request.config.params.page)).toEqual([1, 1])
    pending[0].resolve(response(pending[0].config, page([item(1)])))
    await flushPromises()
    if (busy) expect(wrapper.get(busy).attributes('aria-busy')).toBe('true')
    else expect(wrapper.text()).toContain('加载中')
    pending[1].resolve(response(pending[1].config, page([item(2)])))
    await flushPromises()
    expect(wrapper.get(row(2)).text()).toContain(url === '/audit-logs' ? 'ACTION_2' : url === '/scope-authorizations' ? '#2' : url === '/accounts' ? '账号2' : url === '/lighting-points' ? '点位2' : url === '/facility-assets' ? '资产2' : '通知2')
    if (busy) expect(wrapper.get(busy).attributes('aria-busy')).toBe('false')
    await restartLoad()
    await restartLoad()
    expect(pending).toHaveLength(4)
    pending[3].resolve(response(pending[3].config, page([item(4)])))
    await flushPromises()
    pending[2].resolve(response(pending[2].config, page([item(3)])))
    await flushPromises()
    expect(wrapper.get(row(4)).text()).toContain(url === '/audit-logs' ? 'ACTION_4' : url === '/scope-authorizations' ? '#4' : url === '/accounts' ? '账号4' : url === '/lighting-points' ? '点位4' : url === '/facility-assets' ? '资产4' : '通知4')
  })

  it.each(cases)('$name: 旧错误完成时新请求仍在加载', async ({ component, url, restart, busy }) => {
    const pending: Array<{ config: InternalAxiosRequestConfig, reject: (error: Error) => void, resolve: (value: ReturnType<typeof response>) => void }> = []
    apiClient.defaults.adapter = config => config.url === url ? new Promise((resolve, reject) => pending.push({ config, resolve, reject })) : Promise.resolve(fallback(config))
    const wrapper = await open(component)
    if (restart) await wrapper.findAll('button').find(button => button.text() === restart)!.trigger('click')
    else await wrapper.get('select').setValue('unread')
    await flushPromises()
    expect(pending).toHaveLength(2)
    const old = pending[0]
    old.reject(new AxiosError('old failure', undefined, old.config, undefined, { ...response(old.config, { error: { code: 'INTERNAL_ERROR', message: '旧请求失败' } }), status: 500 }))
    await flushPromises()
    if (busy) expect(wrapper.get(busy).attributes('aria-busy')).toBe('true')
    else expect(wrapper.text()).toContain('加载中')
    expect(useErrorBannerStore(pinia).banner).toBeNull()
    pending[1].resolve(response(pending[1].config, page([])))
    await flushPromises()
  })

  it.each(cases)('$name: 最新请求失败显示错误并结束 loading', async ({ component, url, busy }) => {
    let request: { config: InternalAxiosRequestConfig, reject: (error: Error) => void } | undefined
    apiClient.defaults.adapter = config => config.url === url ? new Promise((_resolve, reject) => { request = { config, reject } }) : Promise.resolve(fallback(config))
    const wrapper = await open(component)
    expect(request).toBeDefined()
    const current = request!
    current.reject(new AxiosError('current failure', undefined, current.config, undefined, { ...response(current.config, { error: { code: 'INTERNAL_ERROR', message: '最新请求失败' } }), status: 500 }))
    await flushPromises()
    expect(useErrorBannerStore(pinia).banner?.message).toBe('最新请求失败（请求编号：-）')
    if (busy) expect(wrapper.get(busy).attributes('aria-busy')).toBe('false')
    else expect(wrapper.text()).not.toContain('加载中')
  })
})

describe('死信列表请求时序', () => {
  it.each(['旧成功先完成', '旧错误先完成', '旧成功后完成'] as const)('%s 不影响较新的死信请求', async order => {
    const requests: Array<{ method: string | undefined, url: string | undefined, params: Record<string, unknown> }> = []
    const pending: Array<{ config: InternalAxiosRequestConfig, resolve: (value: ReturnType<typeof response>) => void, reject: (error: Error) => void }> = []
    apiClient.defaults.adapter = config => {
      if (config.url !== '/notifications/dead-letters') return Promise.resolve(fallback(config))
      requests.push({ method: config.method, url: config.url, params: { ...config.params } })
      if (requests.length === 1) return Promise.resolve(response(config, page([notification(1)], 31, 1, 30)))
      return new Promise((resolve, reject) => pending.push({ config, resolve, reject }))
    }
    const wrapper = await open(NotificationView, true)
    expect(wrapper.get('[data-testid="notification-row-1"]').text()).toContain('通知1')
    await wrapper.get('[data-testid="repeat-page"]').trigger('click')
    await flushPromises()
    expect(requests).toEqual([1, 2, 2].map(pageNumber => ({ method: 'get', url: '/notifications/dead-letters', params: { page: pageNumber, page_size: 30 } })))
    expect(pending).toHaveLength(2)
    const [old, latest] = pending
    if (order === '旧成功后完成') {
      latest.resolve(response(latest.config, page([notification(33)], 31, 2, 30)))
      await flushPromises()
      expect(wrapper.get('[data-testid="notification-row-33"]').text()).toContain('通知33')
      old.resolve(response(old.config, page([notification(32)], 31, 2, 30)))
      await flushPromises()
    } else {
      if (order === '旧错误先完成') {
        old.reject(new AxiosError('old failure', undefined, old.config, undefined, { ...response(old.config, { error: { code: 'INTERNAL_ERROR', message: '旧死信请求失败' } }), status: 500 }))
      } else old.resolve(response(old.config, page([notification(32)], 31, 2, 30)))
      await flushPromises()
      expect(wrapper.text()).toContain('加载中')
      expect(useErrorBannerStore(pinia).banner).toBeNull()
      latest.resolve(response(latest.config, page([notification(33)], 31, 2, 30)))
      await flushPromises()
    }
    expect(wrapper.text()).not.toContain('加载中')
    expect(wrapper.find('[data-testid="notification-row-32"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="notification-row-33"]').text()).toContain('通知33')
    expect(useErrorBannerStore(pinia).banner).toBeNull()
  })
})

describe('列表写后回退', () => {
  it('未读筛选末页标读后保留筛选并回到上一页', async () => {
    const queries: Array<Record<string, unknown>> = []
    let read = false
    const writes: string[] = []
    apiClient.defaults.adapter = async config => {
      if (config.method !== 'get') writes.push(`${config.method} ${config.url}`)
      if (config.url === '/notifications/31/read' && config.method === 'post') { read = true; return response(config, {}) }
      if (config.url !== '/notifications') return fallback(config)
      queries.push({ ...config.params })
      const p = Number(config.params.page)
      return response(config, page(p === 2 && !read ? [notification(31)] : p === 1 ? [notification(1)] : [], read ? 30 : 31, p, 30))
    }
    const wrapper = await open(NotificationView)
    await wrapper.get('select').setValue('unread')
    await flushPromises()
    await wrapper.get('[data-testid="next-page"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="notification-row-31"] button').trigger('click')
    await flushPromises()
    expect(writes).toEqual(['post /notifications/31/read'])
    expect(queries).toEqual([
      { is_read: undefined, event_type: undefined, page: 1, page_size: 30 },
      { is_read: false, event_type: undefined, page: 1, page_size: 30 },
      { is_read: false, event_type: undefined, page: 2, page_size: 30 },
      { is_read: false, event_type: undefined, page: 2, page_size: 30 },
      { is_read: false, event_type: undefined, page: 1, page_size: 30 },
    ])
    expect(wrapper.find('[data-testid="notification-row-31"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="notification-row-1"]').text()).toContain('通知1')
  })

  it('标读最后一条未读通知后显示空态，刷新仍按原筛选请求第一页', async () => {
    const requests: Array<{ method: string | undefined, url: string | undefined, params: unknown }> = []
    let isRead = false
    apiClient.defaults.adapter = async config => {
      requests.push({ method: config.method, url: config.url, params: config.params })
      if (config.method === 'post' && config.url === '/notifications/1/read') {
        isRead = true
        return response(config, {})
      }
      if (config.method !== 'get' || config.url !== '/notifications') return fallback(config)
      const items = isRead && config.params.is_read === false ? [] : [{ ...notification(1), is_read: isRead }]
      return response(config, page(items, items.length, config.params.page, 30))
    }

    const wrapper = await open(NotificationView)
    const readFilter = wrapper.get<HTMLSelectElement>('select')
    const eventFilter = wrapper.get<HTMLInputElement>('input[placeholder^="事件类型"]')
    await eventFilter.setValue('READY')
    await readFilter.setValue('unread')
    await flushPromises()
    const row = '[data-testid="notification-row-1"]'
    expect(wrapper.get(row).text()).toContain('未读')
    expect(wrapper.text()).not.toContain('暂无站内通知')

    const start = requests.length
    await wrapper.get(`${row} button`).trigger('click')
    await flushPromises()
    const filteredPage = { method: 'get', url: '/notifications', params: { is_read: false, event_type: 'READY', page: 1, page_size: 30 } }
    expect(requests.slice(start)).toEqual([
      { method: 'post', url: '/notifications/1/read', params: undefined },
      filteredPage,
    ])
    expect(wrapper.text()).toContain('暂无站内通知')
    expect(wrapper.find(row).exists()).toBe(false)
    expect(wrapper.find('[data-testid="next-page"]').exists()).toBe(false)
    expect(readFilter.element.value).toBe('unread')
    expect(eventFilter.element.value).toBe('READY')

    const refresh = wrapper.findAll('button').find(button => button.text() === '刷新')
    expect(refresh).toBeDefined()
    await refresh!.trigger('click')
    await flushPromises()
    expect(requests.slice(start + 2).filter(request => request.url === '/notifications' || request.method !== 'get')).toEqual([filteredPage])
    expect(wrapper.text()).toContain('暂无站内通知')
    expect(wrapper.find(row).exists()).toBe(false)
  })

  it('启用授权末页停用后回退并保留筛选', async () => {
    const queries: Array<Record<string, unknown>> = []
    let inactive = false
    const writes: string[] = []
    apiClient.defaults.adapter = async config => {
      if (config.method !== 'get') writes.push(`${config.method} ${config.url}`)
      if (config.url === '/scope-authorizations/21' && config.method === 'delete') { inactive = true; return response(config, {}) }
      if (config.url !== '/scope-authorizations') return fallback(config)
      queries.push({ ...config.params })
      const p = Number(config.params.page)
      return response(config, page(p === 2 && !inactive ? [scope(21)] : p === 1 ? [scope(1)] : [], inactive ? 20 : 21, p))
    }
    const wrapper = await open(ScopeView)
    await wrapper.get('[data-testid="next-page"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="scope-row-21-1-INSPECT"] button').trigger('click')
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="停用授权确认"]')).not.toBeNull())
    const dialog = document.querySelector('[role="dialog"][aria-label="停用授权确认"]')!
    Array.from(dialog.querySelectorAll('button')).find(button => button.textContent?.trim() === '确认停用')!.click()
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="停用授权确认"]')).toBeNull())
    await flushPromises()
    expect(writes).toEqual(['delete /scope-authorizations/21'])
    expect(queries).toEqual([1, 2, 2, 1].map(pageNumber => ({ account_id: undefined, region_id: undefined, scope_type: undefined, is_active: true, page: pageNumber, page_size: 20 })))
    expect(wrapper.find('[data-testid="scope-row-21-1-INSPECT"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="scope-row-1-1-INSPECT"]').text()).toContain('#1')
  })

  it('软停用最后一条启用授权后总数归零，再查询仍按原筛选请求第一页', async () => {
    const record = scope(1)
    const requests: Array<{ method: string | undefined, url: string | undefined, params: unknown }> = []
    apiClient.defaults.adapter = async config => {
      if (config.url === '/scope-authorizations' || config.method !== 'get') {
        requests.push({ method: config.method, url: config.url, params: config.params })
      }
      if (config.method === 'delete' && config.url === '/scope-authorizations/1') {
        record.is_active = false
        return response(config, {})
      }
      if (config.method !== 'get' || config.url !== '/scope-authorizations') return fallback(config)
      const filtered = [record].filter(item => config.params.is_active === undefined || item.is_active === config.params.is_active)
      return response(config, page(filtered.map(item => ({ ...item })), filtered.length, config.params.page))
    }

    const wrapper = await open(ScopeView)
    const row = '[data-testid="scope-row-1-1-INSPECT"]'
    const activeFilter = wrapper.get<HTMLSelectElement>('label.filter-field--compact select')
    const filteredPage = {
      method: 'get',
      url: '/scope-authorizations',
      params: { account_id: undefined, region_id: undefined, scope_type: undefined, is_active: true, page: 1, page_size: 20 },
    }
    expect(requests).toEqual([filteredPage])
    expect(activeFilter.element.value).toBe('true')
    expect(wrapper.get('.admin-result-total').text()).toBe('共 1 条授权')
    expect(wrapper.get(row).text()).toContain('已启用')

    await wrapper.get(`${row} button`).trigger('click')
    const dialogSelector = '[role="dialog"][aria-label="停用授权确认"]'
    await vi.waitFor(() => expect(document.querySelector(dialogSelector)).not.toBeNull())
    const dialog = document.querySelector(dialogSelector)!
    Array.from(dialog.querySelectorAll('button')).find(button => button.textContent?.trim() === '确认停用')!.click()
    await vi.waitFor(() => expect(document.querySelector(dialogSelector)).toBeNull())
    await flushPromises()
    expect(requests).toEqual([filteredPage, { method: 'delete', url: '/scope-authorizations/1', params: undefined }, filteredPage])
    expect(wrapper.get('.admin-result-total').text()).toBe('共 0 条授权')
    expect(wrapper.text()).toContain('暂无授权记录')
    expect(wrapper.find(row).exists()).toBe(false)
    expect(wrapper.find('[data-testid="next-page"]').exists()).toBe(false)
    expect(activeFilter.element.value).toBe('true')

    await wrapper.findAll('button').find(button => button.text() === '查询')!.trigger('click')
    await flushPromises()
    expect(requests.slice(3)).toEqual([filteredPage])
    expect(wrapper.get('.admin-result-total').text()).toBe('共 0 条授权')
    expect(wrapper.text()).toContain('暂无授权记录')
  })

  it.each([['retry', 'notification-retry-btn'], ['acknowledge', 'notification-acknowledge-btn']])('死信末页 %s 后回退', async (action, button) => {
    const queries: Array<Record<string, unknown>> = []
    let removed = false
    const writes: string[] = []
    apiClient.defaults.adapter = async config => {
      if (config.method !== 'get') writes.push(`${config.method} ${config.url}`)
      if (config.url === `/notifications/31/${action}` && config.method === 'post') { removed = true; return response(config, {}) }
      if (config.url !== '/notifications/dead-letters') return fallback(config)
      queries.push({ ...config.params })
      const p = Number(config.params.page)
      return response(config, page(p === 2 && !removed ? [notification(31)] : p === 1 ? [notification(1)] : [], removed ? 30 : 31, p, 30))
    }
    const wrapper = await open(NotificationView, true)
    await wrapper.get('[data-testid="next-page"]').trigger('click')
    await flushPromises()
    await wrapper.get(`[data-testid="notification-row-31"] [data-testid="${button}"]`).trigger('click')
    await flushPromises()
    expect(writes).toEqual([`post /notifications/31/${action}`])
    expect(queries).toEqual([1, 2, 2, 1].map(pageNumber => ({ page: pageNumber, page_size: 30 })))
    expect(wrapper.find('[data-testid="notification-row-31"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="notification-row-1"]').text()).toContain('通知1')
  })

  it('未来授权显示启用状态和未来起始时间', async () => {
    apiClient.defaults.adapter = async config => config.url === '/scope-authorizations' ? response(config, page([scope(5, '2099-01-01T00:00:00Z')])) : fallback(config)
    const wrapper = await open(ScopeView)
    const row = wrapper.get('[data-testid="scope-row-5-1-INSPECT"]')
    expect(row.text()).toContain('2099')
    expect(row.text()).toContain('已启用')
    expect(row.text()).toContain('无截止时间')
    expect(row.text()).not.toContain('长期有效')
  })
})
