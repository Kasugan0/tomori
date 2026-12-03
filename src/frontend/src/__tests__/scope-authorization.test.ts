import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ArcoVue from '@arco-design/web-vue'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { setConfirmContext } from '@/shared/confirm'
import AccessibleModal from '@/components/AccessibleModal.vue'
import { useAuthStore } from '@/stores/auth'
import { router } from '@/router'
import ScopeAuthorizationView from '@/views/admin/ScopeAuthorizationView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useMetadataStore } from '@/stores/metadata'
import { useInspectionStore } from '@/stores/inspection'
import { useErrorBannerStore } from '@/stores/errorBanner'

let originalAdapter: typeof apiClient.defaults.adapter
let savedAuth: ReturnType<typeof useAuthStore>['$state']
let savedMetadata: ReturnType<typeof useMetadataStore>['$state']
let savedInspection: ReturnType<typeof useInspectionStore>['$state']
let savedBanner: ReturnType<typeof useErrorBannerStore>['$state']
let savedStorage: Array<[string, string]>
let savedPath: string
let savedTitle: string
let writes: Array<{ method: string | undefined, url: string | undefined, body: unknown }>
let queries: Array<Record<string, unknown>>
enableAutoUnmount(afterEach)
beforeEach(() => {
  originalAdapter = apiClient.defaults.adapter
  savedAuth = { ...useAuthStore(pinia).$state }
  savedMetadata = { ...useMetadataStore(pinia).$state }
  savedInspection = { ...useInspectionStore(pinia).$state }
  savedBanner = { ...useErrorBannerStore(pinia).$state }
  savedStorage = Array.from({ length: sessionStorage.length }, (_, index) => {
    const key = sessionStorage.key(index)!
    return [key, sessionStorage.getItem(key)!] as [string, string]
  })
  savedPath = router.currentRoute.value.fullPath
  savedTitle = document.title
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
  writes = []
  queries = []
  useMetadataStore(pinia).accounts = []
  useMetadataStore(pinia).regions = []
  let active = true
  apiClient.defaults.adapter = async config => {
    if (config.url === '/scope-authorizations/4' && config.method === 'delete') active = false
    if (config.url === '/scope-authorizations' && config.method === 'get') queries.push({ ...config.params })
    if (config.method !== 'get') writes.push({ method: config.method, url: config.url, body: typeof config.data === 'string' ? JSON.parse(config.data) : config.data })
    let data: unknown = { id: 4 }
    if (config.url === '/regions') data = [{ id: 1, name: '东区', region_code: 'E' }]
    if (config.url === '/accounts') data = { items: [{ id: 7, username: 'inspector', full_name: '巡查员', role_code: 'INSPECTOR' }, { id: 8, username: 'technician', full_name: '维修员', role_code: 'TECHNICIAN' }, { id: 9, username: 'admin', full_name: '管理员', role_code: 'ADMIN' }], total: 3, page: 1, page_size: 100 }
    if (config.url === '/scope-authorizations' && config.method === 'get') data = { items: [{ id: 4, account_id: 7, region_id: 1, scope_type: 'INSPECT', is_active: active, valid_from: '2026-01-01' }], total: 1, page: 1, page_size: 20 }
    return { data, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
})
afterEach(async () => {
  try {
    const auth = useAuthStore(pinia)
    Object.assign(auth.$state, savedAuth)
    if (auth.isAuthenticated) auth.meLoaded = true
    await router.replace(savedPath)
    await flushPromises()
  } finally {
    Object.assign(useAuthStore(pinia).$state, savedAuth)
    Object.assign(useMetadataStore(pinia).$state, savedMetadata)
    Object.assign(useInspectionStore(pinia).$state, savedInspection)
    Object.assign(useErrorBannerStore(pinia).$state, savedBanner)
    sessionStorage.clear()
    savedStorage.forEach(([key, value]) => sessionStorage.setItem(key, value))
    document.title = savedTitle
    apiClient.defaults.adapter = originalAdapter
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    vi.unstubAllEnvs()
  }
})

async function openScopes() {
  const wrapper = mount(ScopeAuthorizationView, { attachTo: document.body, global: { plugins: [pinia, ArcoVue], stubs: { transition: false } } })
  setConfirmContext(wrapper.vm.$.appContext)
  await flushPromises()
  return wrapper
}

function field(wrapper: ReturnType<typeof mount>, name: string, dialog = false) {
  const scope = dialog ? wrapper.get('.dialog-grid') : wrapper.get('.filter-row')
  const label = scope.findAll('label').find(item => item.find('span, div').exists() && item.get('span, div').text() === name)
  expect(label).toBeDefined()
  return label!
}

async function choose(wrapper: ReturnType<typeof mount>, name: string, option: string, dialog = false) {
  const label = field(wrapper, name, dialog)
  await label.get('.arco-select').trigger('click')
  await flushPromises()
  const item = Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option')).find(el => el.textContent?.trim() === option && !el.closest('[style*="display: none"]'))
  expect(item).toBeDefined()
  if (dialog) expect(label.element.closest('[role="dialog"]')?.contains(item!)).toBe(true)
  item!.click()
  await flushPromises()
  expect(label.text()).toContain(option)
}

async function confirmButton(text: string) {
  await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="停用授权确认"]')).not.toBeNull())
  const dialog = document.querySelector('[role="dialog"][aria-label="停用授权确认"]')!
  const button = Array.from(dialog.querySelectorAll('button')).find(item => item.textContent?.trim() === text)
  expect(button).toBeDefined()
  button!.click()
  await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="停用授权确认"]')).toBeNull())
  await flushPromises()
}

describe('scope authorization', () => {
  it('associates filter and editor labels with actual select inputs', async () => {
    const wrapper = await openScopes()
    for (const name of ['授权账号', '区域范围', '授权类型', '启用状态']) {
      const label = field(wrapper, name)
      expect(Array.from((label.get('input').element as HTMLInputElement).labels ?? [])).toContain(label.element)
    }
    await wrapper.findAll('button').find(button => button.text() === '新增区域授权')!.trigger('click')
    for (const name of ['被授权账号', '运维区域', '授权类型 (scope_type)']) {
      const label = field(wrapper, name, true)
      expect(Array.from((label.get('input').element as HTMLInputElement).labels ?? [])).toContain(label.element)
    }
    wrapper.unmount()
  })

  it('requests a selected remote page once', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/scope-authorizations' && config.method === 'get') response.data.total = 41
      return response
    }
    const wrapper = await openScopes()
    const count = queries.length
    await wrapper.findAll('li.arco-pagination-item').find(item => item.text() === '2')!.trigger('click')
    await flushPromises()
    expect(queries).toHaveLength(count + 1)
    expect(queries.at(-1)).toMatchObject({ page: 2 })
    wrapper.unmount()
  })

  it('displays activation and validity independently', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/scope-authorizations' && config.method === 'get') {
        response.data = {
          items: [
            { id: 4, account_id: 7, region_id: 1, scope_type: 'INSPECT', is_active: false, valid_from: '2026-01-01T00:00:00Z' },
            { id: 5, account_id: 8, region_id: 1, scope_type: 'REPAIR', is_active: true, valid_from: '2026-01-01T00:00:00Z', valid_to: '2026-02-01T00:00:00Z' },
          ],
          total: 2,
          page: 1,
          page_size: 20,
        }
      }
      return response
    }
    const wrapper = await openScopes()
    const row = wrapper.get('[data-testid="scope-row-7-1-INSPECT"]')
    expect(row.text()).toContain('已停用')
    expect(row.text()).toContain('无截止时间')
    expect(row.find('button').exists()).toBe(false)
    const bounded = wrapper.get('[data-testid="scope-row-8-1-REPAIR"]')
    expect(bounded.text()).toContain('已启用')
    expect(bounded.text()).toContain('止')
    expect(bounded.text()).not.toContain('长期有效')
    expect(bounded.find('button').exists()).toBe(true)
    expect(writes).toHaveLength(0)
    wrapper.unmount()
  })

  it('keeps the grant form open when the server rejects a duplicate authorization', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      if (config.url === '/scope-authorizations' && config.method === 'post') {
        const response: AxiosResponse = { data: { error: { code: 'SCOPE_CONFLICT', message: '授权已存在' } }, status: 409, statusText: 'Conflict', headers: new AxiosHeaders(), config }
        throw new AxiosError('conflict', undefined, config, undefined, response)
      }
      return next(config)
    }
    const wrapper = await openScopes()
    await wrapper.findAll('button').find(button => button.text() === '新增区域授权')!.trigger('click')
    await choose(wrapper, '被授权账号', '巡查员 (inspector · 巡查员)', true)
    await wrapper.findAll('button').find(button => button.text() === '确认授予')!.trigger('click')
    await flushPromises()
    expect(useErrorBannerStore(pinia).banner).toMatchObject({ httpStatus: 409, message: '授权已存在' })
    expect(field(wrapper, '被授权账号', true).text()).toContain('巡查员')
    expect(wrapper.findComponent(AccessibleModal).props('visible')).toBe(true)
    expect(wrapper.findComponent(AccessibleModal).emitted('update:visible') ?? []).not.toContainEqual([false])
    wrapper.unmount()
  })

  it('filters authorizations by account, region, type and inactive state, then resets', async () => {
    const wrapper = await openScopes()
    await choose(wrapper, '授权账号', '巡查员 (inspector)')
    await choose(wrapper, '区域范围', '东区')
    await choose(wrapper, '授权类型', '巡查/验收权 (INSPECT)')
    await choose(wrapper, '启用状态', '仅已停用')
    await wrapper.findAll('button').find(button => button.text() === '查询')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ account_id: 7, region_id: 1, scope_type: 'INSPECT', is_active: false, page: 1 })
    for (const name of ['授权账号', '区域范围', '授权类型']) await field(wrapper, name).get('.arco-select-view-clear-btn').trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '查询')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ account_id: undefined, region_id: undefined, scope_type: undefined, is_active: false, page: 1 })
    await wrapper.findAll('button').find(button => button.text() === '重置')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ account_id: undefined, region_id: undefined, scope_type: undefined, is_active: undefined, page: 1 })
    wrapper.unmount()
  })

  it('does not deactivate when the global router navigates during confirmation', async () => {
    await router.push('/login')
    const wrapper = await openScopes()
    await wrapper.get('[data-testid="scope-row-7-1-INSPECT"] button').trigger('click')
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="停用授权确认"]')).not.toBeNull())
    await router.push('/missing-scope-confirm-test')
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="停用授权确认"]')).toBeNull())
    await flushPromises()
    expect(writes).toHaveLength(0)
    wrapper.unmount()
  })

  it('does not deactivate when the session changes while confirmation is open', async () => {
    const wrapper = await openScopes()
    await wrapper.get('[data-testid="scope-row-7-1-INSPECT"] button').trigger('click')
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="停用授权确认"]')).not.toBeNull())
    expect(writes).toHaveLength(0)
    useAuthStore(pinia).clearSession()
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="停用授权确认"]')).toBeNull())
    await flushPromises()
    expect(writes).toHaveLength(0)
    wrapper.unmount()
  })

  it('does not deactivate authorization when confirmation is cancelled', async () => {
    const wrapper = await openScopes()
    await wrapper.get('[data-testid="scope-row-7-1-INSPECT"] button').trigger('click')
    expect(writes).toHaveLength(0)
    await confirmButton('取消')
    expect(writes).toHaveLength(0)
    expect(wrapper.get('[data-testid="scope-row-7-1-INSPECT"]').text()).toContain('已启用')
    wrapper.unmount()
  })

  it.each([['8', 'REPAIR'], ['9', 'MANAGE']] as const)('uses the account role to select %s authorization', async (id, expectedScope) => {
    const wrapper = await openScopes()
    await wrapper.findAll('button').find(button => button.text() === '新增区域授权')!.trigger('click')
    await choose(wrapper, '被授权账号', id === '8' ? '维修员 (technician · 维修人员)' : '管理员 (admin · 运维管理员)', true)
    expect(field(wrapper, '授权类型 (scope_type)', true).text()).toContain(expectedScope)
    await wrapper.get('input[placeholder="可选"]').setValue('值班授权')
    await wrapper.findAll('button').find(button => button.text() === '确认授予')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ body: { account_id: Number(id), region_id: 1, scope_type: expectedScope, remark: '值班授权', valid_to: null } })
    wrapper.unmount()
  })

  it('selects scope from the account role and rejects an inverted validity interval', async () => {
    vi.stubEnv('TZ', 'Asia/Shanghai')
    const wrapper = await openScopes()
    expect(wrapper.get('[data-testid="scope-row-7-1-INSPECT"]').text()).toContain('巡查员')
    await wrapper.findAll('button').find(button => button.text() === '新增区域授权')!.trigger('click')
    const save = wrapper.findAll('button').find(button => button.text() === '确认授予')!
    await save.trigger('click')
    expect(writes).toHaveLength(0)
    await choose(wrapper, '被授权账号', '巡查员 (inspector · 巡查员)', true)
    expect(field(wrapper, '授权类型 (scope_type)', true).text()).toContain('INSPECT')
    const dates = wrapper.findAll('input[type="datetime-local"]')
    await dates[0].setValue('2026-01-02T10:00')
    await dates[1].setValue('2026-01-01T10:00')
    await save.trigger('click')
    expect(writes).toHaveLength(0)
    await dates[1].setValue('2026-01-03T10:00')
    await save.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'post', url: '/scope-authorizations', body: { account_id: 7, region_id: 1, scope_type: 'INSPECT', remark: null } })
    expect(writes[0].body).toMatchObject({ valid_from: '2026-01-02T02:00:00.000Z', valid_to: '2026-01-03T02:00:00.000Z' })
    wrapper.unmount()
  })

  it('requires confirmation to deactivate an existing authorization', async () => {
    const wrapper = await openScopes()
    await wrapper.get('[data-testid="scope-row-7-1-INSPECT"] button').trigger('click')
    expect(writes).toHaveLength(0)
    await confirmButton('确认停用')
    expect(writes).toHaveLength(1)
    expect(writes[0]).toMatchObject({ method: 'delete', url: '/scope-authorizations/4' })
    const row = wrapper.get('[data-testid="scope-row-7-1-INSPECT"]')
    expect(row.text()).toContain('已停用')
    expect(row.find('button').exists()).toBe(false)
    wrapper.unmount()
  })
})
