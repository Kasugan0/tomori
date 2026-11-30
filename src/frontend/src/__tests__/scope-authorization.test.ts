import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { ElMessageBox } from 'element-plus'
import ScopeAuthorizationView from '@/views/admin/ScopeAuthorizationView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useMetadataStore } from '@/stores/metadata'
import { useErrorBannerStore } from '@/stores/errorBanner'

const originalAdapter = apiClient.defaults.adapter
let writes: Array<{ method: string | undefined, url: string | undefined, body: unknown }>
let queries: Array<Record<string, unknown>>
beforeEach(() => {
  writes = []
  queries = []
  useMetadataStore(pinia).accounts = []
  useMetadataStore(pinia).regions = []
  vi.spyOn(ElMessageBox, 'confirm').mockImplementation(() => Promise.resolve('confirm') as ReturnType<typeof ElMessageBox.confirm>)
  apiClient.defaults.adapter = async config => {
    if (config.url === '/scope-authorizations' && config.method === 'get') queries.push({ ...config.params })
    if (config.method !== 'get') writes.push({ method: config.method, url: config.url, body: typeof config.data === 'string' ? JSON.parse(config.data) : config.data })
    let data: unknown = { id: 4 }
    if (config.url === '/regions') data = [{ id: 1, name: '东区', region_code: 'E' }]
    if (config.url === '/accounts') data = { items: [{ id: 7, username: 'inspector', full_name: '巡查员', role_code: 'INSPECTOR' }, { id: 8, username: 'technician', full_name: '维修员', role_code: 'TECHNICIAN' }, { id: 9, username: 'admin', full_name: '管理员', role_code: 'ADMIN' }], total: 3, page: 1, page_size: 100 }
    if (config.url === '/scope-authorizations' && config.method === 'get') data = { items: [{ id: 4, account_id: 7, region_id: 1, scope_type: 'INSPECT', is_active: true, valid_from: '2026-01-01' }], total: 1, page: 1, page_size: 20 }
    return { data, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
})
afterEach(() => { apiClient.defaults.adapter = originalAdapter; vi.restoreAllMocks() })

async function openScopes() {
  const wrapper = mount(ScopeAuthorizationView, { global: { plugins: [pinia], stubs: {
    ElSelect: { props: ['modelValue'], emits: ['update:modelValue', 'change'], template: '<select :value="modelValue" @change="e => { const v = e.target.value; const x = v !== \u0027\u0027 && !isNaN(Number(v)) ? Number(v) : v; $emit(\u0027update:modelValue\u0027, x); $emit(\u0027change\u0027, x) }"><option value=""></option><slot /></select>' },
    ElOption: { props: ['value', 'label'], template: '<option :value="value">{{ label }}</option>' },
    ElTag: { template: '<span><slot /></span>' }, ElPagination: true,
    ElDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>' },
  } } })
  await flushPromises()
  return wrapper
}

describe('scope authorization', () => {
  it('shows ended authorizations as inactive without offering another deactivation', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/scope-authorizations' && config.method === 'get') response.data = { items: [{ id: 4, account_id: 7, region_id: 1, scope_type: 'INSPECT', is_active: false, valid_from: '2026-01-01T00:00:00Z', valid_to: '2026-02-01T00:00:00Z' }], total: 1, page: 1, page_size: 20 }
      return response
    }
    const wrapper = await openScopes()
    const row = wrapper.get('[data-testid="scope-row-7-1-INSPECT"]')
    expect(row.text()).toContain('已停用')
    expect(row.text()).toContain('止')
    expect(row.text()).not.toContain('长期有效')
    expect(row.find('button').exists()).toBe(false)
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
    await wrapper.get('select[aria-label="被授权账号"]').setValue('7')
    await wrapper.findAll('button').find(button => button.text() === '确认授予')!.trigger('click')
    await flushPromises()
    expect(useErrorBannerStore(pinia).banner).toMatchObject({ httpStatus: 409, message: '授权已存在' })
    expect(wrapper.get('select[aria-label="被授权账号"]').element).toHaveProperty('value', '7')
    wrapper.unmount()
  })

  it('filters authorizations by account, region, type and inactive state, then resets', async () => {
    const wrapper = await openScopes()
    await wrapper.get('select[aria-label="授权账号"]').setValue('7')
    await wrapper.get('select[aria-label="区域范围"]').setValue('1')
    await wrapper.get('select[aria-label="授权类型"]').setValue('INSPECT')
    await wrapper.get('select[aria-label="授权状态"]').setValue('false')
    await wrapper.findAll('button').find(button => button.text() === '查询')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ account_id: 7, region_id: 1, scope_type: 'INSPECT', is_active: false, page: 1 })
    await wrapper.findAll('button').find(button => button.text() === '重置')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ account_id: undefined, region_id: undefined, scope_type: undefined, is_active: undefined, page: 1 })
    wrapper.unmount()
  })

  it('does not deactivate authorization when confirmation is cancelled', async () => {
    vi.mocked(ElMessageBox.confirm).mockRejectedValueOnce('cancel')
    const wrapper = await openScopes()
    await wrapper.get('[data-testid="scope-row-7-1-INSPECT"] button').trigger('click')
    await flushPromises()
    expect(ElMessageBox.confirm).toHaveBeenCalledOnce()
    expect(writes).toHaveLength(0)
    expect(wrapper.get('[data-testid="scope-row-7-1-INSPECT"]').text()).toContain('有效')
    wrapper.unmount()
  })

  it.each([['8', 'REPAIR'], ['9', 'MANAGE']] as const)('uses the account role to select %s authorization', async (id, expectedScope) => {
    const wrapper = await openScopes()
    await wrapper.findAll('button').find(button => button.text() === '新增区域授权')!.trigger('click')
    await wrapper.get('select[aria-label="被授权账号"]').setValue(id)
    expect((wrapper.get('select[aria-label="授权类型 (scope_type)"]').element as HTMLSelectElement).value).toBe(expectedScope)
    await wrapper.get('input[placeholder="可选"]').setValue('值班授权')
    await wrapper.findAll('button').find(button => button.text() === '确认授予')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ body: { account_id: Number(id), region_id: 1, scope_type: expectedScope, remark: '值班授权', valid_to: null } })
    wrapper.unmount()
  })

  it('selects scope from the account role and rejects an inverted validity interval', async () => {
    const wrapper = await openScopes()
    expect(wrapper.get('[data-testid="scope-row-7-1-INSPECT"]').text()).toContain('巡查员')
    await wrapper.findAll('button').find(button => button.text() === '新增区域授权')!.trigger('click')
    const save = wrapper.findAll('button').find(button => button.text() === '确认授予')!
    await save.trigger('click')
    expect(writes).toHaveLength(0)
    await wrapper.get('select[aria-label="被授权账号"]').setValue('7')
    expect((wrapper.get('select[aria-label="授权类型 (scope_type)"]').element as HTMLSelectElement).value).toBe('INSPECT')
    const dates = wrapper.findAll('input[type="datetime-local"]')
    await dates[0].setValue('2026-01-02T10:00')
    await dates[1].setValue('2026-01-01T10:00')
    await save.trigger('click')
    expect(writes).toHaveLength(0)
    await dates[1].setValue('2026-01-03T10:00')
    await save.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'post', url: '/scope-authorizations', body: { account_id: 7, region_id: 1, scope_type: 'INSPECT', remark: null } })
    expect((writes[0].body as { valid_to: string }).valid_to).toMatch(/Z$/)
    wrapper.unmount()
  })

  it('requires confirmation to deactivate an existing authorization', async () => {
    const wrapper = await openScopes()
    await wrapper.get('[data-testid="scope-row-7-1-INSPECT"] button').trigger('click')
    await flushPromises()
    expect(ElMessageBox.confirm).toHaveBeenCalledOnce()
    expect(writes[0]).toMatchObject({ method: 'delete', url: '/scope-authorizations/4' })
    wrapper.unmount()
  })
})
