import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import AccountAdminView from '@/views/admin/AccountAdminView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'

const originalAdapter = apiClient.defaults.adapter
let writes: Array<{ method: string | undefined, url: string | undefined, body: unknown }>
let queries: Array<Record<string, unknown>>
const account: NonNullable<ReturnType<typeof useAuthStore>['account']> = { id: 1, username: 'admin', full_name: '管理员', role_code: 'ADMIN', status: 'ACTIVE', skills: [], max_active_dispatch: 3, employee_no: null, phone: null, email: null, token_version: 1, manager_account_id: null, last_login_at: null, created_at: '2026-01-01' }
const technician = { ...account, id: 2, username: 'tech', full_name: '维修员', role_code: 'TECHNICIAN' as const }

beforeEach(() => {
  writes = []
  queries = []
  const auth = useAuthStore(pinia)
  auth.clearSession()
  auth.token = 'token'
  auth.roleCode = 'ADMIN'
  auth.account = account
  apiClient.defaults.adapter = async config => {
    if (config.method === 'get' && config.url === '/accounts') queries.push({ ...config.params })
    if (config.method !== 'get') writes.push({ method: config.method, url: config.url, body: typeof config.data === 'string' ? JSON.parse(config.data) : config.data })
    const data = config.url === '/roles' ? [] : config.method === 'get' ? { items: [account, technician], total: 2, page: 1, page_size: 20 } : account
    return { data, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
})
afterEach(() => { apiClient.defaults.adapter = originalAdapter; useErrorBannerStore(pinia).clear(); useAuthStore(pinia).clearSession() })

async function openAccounts() {
  const wrapper = mount(AccountAdminView, { global: { plugins: [pinia], stubs: {
    ElSelect: { props: ['disabled', 'modelValue'], emits: ['update:modelValue'], template: '<select :disabled="disabled" :value="modelValue" @change="$emit(\u0027update:modelValue\u0027, $event.target.value)"><slot /></select>' }, ElOption: { props: ['value', 'label'], template: '<option :value="value">{{ label }}</option>' }, ElTag: { template: '<span><slot /></span>' }, ElPagination: true,
    ElDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>' },
  } } })
  await flushPromises()
  return wrapper
}

describe('account administration', () => {
  it('reports a role lookup failure and recovers when the list is queried again', async () => {
    useErrorBannerStore(pinia).clear()
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let first = true
    apiClient.defaults.adapter = async config => {
      if (config.url === '/roles' && first) {
        first = false
        const response: AxiosResponse = { data: { error: { code: 'SERVER_ERROR', message: '角色列表暂不可用' } }, status: 500, statusText: 'Error', headers: new AxiosHeaders(), config }
        throw new AxiosError('failed', undefined, config, undefined, response)
      }
      return next(config)
    }
    const wrapper = await openAccounts()
    expect(useErrorBannerStore(pinia).banner?.code).toBe('SERVER_ERROR')
    expect(wrapper.find('[data-testid="account-row-2"]').exists()).toBe(false)
    await wrapper.findAll('button').find(button => button.text() === '查询')!.trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="account-row-2"]').text()).toContain('维修员')
    wrapper.unmount()
  })

  it('displays server role descriptions and disabled account status', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/roles') response.data = [{ id: 1, code: 'TECHNICIAN', name: '维修人员', description: '处理现场维修' }]
      if (config.url === '/accounts' && config.method === 'get') response.data.items = [{ ...technician, status: 'DISABLED' }]
      return response
    }
    const wrapper = await openAccounts()
    expect(wrapper.text()).toContain('处理现场维修')
    expect(wrapper.get('[data-testid="account-row-2"]').text()).toContain('DISABLED')
    const roleLabels = wrapper.get('select[aria-label="系统角色"]').findAll('option').map(option => option.text())
    expect(roleLabels.some(label => label.includes('维修人员'))).toBe(true)
    wrapper.unmount()
  })

  it('searches accounts using combined filters and resets them', async () => {
    const wrapper = await openAccounts()
    await wrapper.get('select[aria-label="系统角色"]').setValue('TECHNICIAN')
    await wrapper.get('select[aria-label="账号状态"]').setValue('ACTIVE')
    await wrapper.get('#account-keyword').setValue('  tech  ')
    await wrapper.findAll('button').find(button => button.text() === '查询')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ role_code: 'TECHNICIAN', status: 'ACTIVE', keyword: 'tech', page: 1 })
    await wrapper.findAll('button').find(button => button.text() === '重置')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ role_code: undefined, status: undefined, keyword: undefined, page: 1 })
    wrapper.unmount()
  })

  it('updates another account contact details and dispatch capacity', async () => {
    const wrapper = await openAccounts()
    await wrapper.get('[data-testid="account-row-2"]').findAll('button')[0].trigger('click')
    await wrapper.get('input[placeholder="如 EMP-001"]').setValue('EMP-123')
    await wrapper.findAll('label').find(label => label.text().includes('手机号'))!.get('input').setValue('13900000000')
    await wrapper.get('input[type="email"]').setValue('tech@example.com')
    await wrapper.get('input[type="number"]').setValue('5')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'patch', url: '/accounts/2', body: { employee_no: 'EMP-123', phone: '13900000000', email: 'tech@example.com', max_active_dispatch: 5 } })
    wrapper.unmount()
  })

  it('allows changing another account status without changing its role or username', async () => {
    const wrapper = await openAccounts()
    await wrapper.get('[data-testid="account-row-2"]').findAll('button')[0].trigger('click')
    const select = wrapper.get('select[aria-label="账号状态（禁止修改自身状态）"]')
    expect(select.attributes('disabled')).toBeUndefined()
    await select.setValue('DISABLED')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'patch', url: '/accounts/2', body: { status: 'DISABLED' } })
    expect(writes[0].body).not.toHaveProperty('role_code')
    expect(writes[0].body).not.toHaveProperty('username')
    wrapper.unmount()
  })

  it('blocks out-of-range dispatch capacity and submits the upper bound', async () => {
    const wrapper = await openAccounts()
    await wrapper.get('[data-testid="account-row-1"]').findAll('button')[0].trigger('click')
    const capacity = wrapper.get('input[type="number"]')
    const save = wrapper.findAll('button').find(button => button.text() === '保存')!
    await capacity.setValue('0')
    await save.trigger('click')
    expect(writes).toHaveLength(0)
    await capacity.setValue('21')
    await save.trigger('click')
    expect(writes).toHaveLength(0)
    await capacity.setValue('20')
    await save.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'patch', body: { max_active_dispatch: 20 } })
    wrapper.unmount()
  })

  it('validates required fields, username and password before creating an account', async () => {
    const wrapper = await openAccounts()
    await wrapper.findAll('button').find(button => button.text() === '新建账号')!.trigger('click')
    const save = wrapper.findAll('button').find(button => button.text() === '保存')!
    await save.trigger('click')
    expect(writes).toHaveLength(0)
    await wrapper.get('.dialog-grid > label:nth-child(3) input').setValue('新维修员')
    await wrapper.get('input[placeholder="小写字母/数字开头，3–64位"]').setValue('INVALID')
    await save.trigger('click')
    expect(writes).toHaveLength(0)
    await wrapper.get('input[placeholder="小写字母/数字开头，3–64位"]').setValue('tech-1')
    await wrapper.get('input[type="password"]').setValue('short')
    await save.trigger('click')
    expect(writes).toHaveLength(0)
    await wrapper.get('input[type="password"]').setValue('safe-test-password')
    await save.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'post', url: '/accounts', body: { username: 'tech-1', password: 'safe-test-password', full_name: '新维修员', role_code: 'TECHNICIAN', max_active_dispatch: 3 } })
    wrapper.unmount()
  })

  it('prevents a logged-in administrator from changing their own status', async () => {
    const wrapper = await openAccounts()
    await wrapper.get('[data-testid="account-row-1"]').findAll('button')[0].trigger('click')
    expect(wrapper.get('input[placeholder="小写字母/数字开头，3–64位"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('select[aria-label="账号状态（禁止修改自身状态）"]').attributes('disabled')).toBeDefined()
    await wrapper.get('.dialog-grid > label:nth-child(2) input').setValue('管理员更新')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'patch', url: '/accounts/1', body: { full_name: '管理员更新' } })
    expect(writes[0].body).not.toHaveProperty('status')
    wrapper.unmount()
  })

  it('rejects short passwords and submits a reset for the selected account', async () => {
    const wrapper = await openAccounts()
    await wrapper.get('[data-testid="account-row-1"]').findAll('button')[1].trigger('click')
    await wrapper.get('input[type="password"]').setValue('short')
    const reset = wrapper.findAll('button').find(button => button.text() === '确认重置')!
    await reset.trigger('click')
    expect(writes).toHaveLength(0)
    await wrapper.get('input[type="password"]').setValue('safe-test-password')
    await reset.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ url: '/accounts/1/reset-password', body: { new_password: 'safe-test-password' } })
    wrapper.unmount()
  })
})
