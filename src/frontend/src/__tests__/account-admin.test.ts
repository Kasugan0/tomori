import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ArcoVue, { Message } from '@arco-design/web-vue'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import AccountAdminView from '@/views/admin/AccountAdminView.vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'

const originalAdapter = apiClient.defaults.adapter
let writes: Array<{ method: string | undefined, url: string | undefined, body: unknown }>
let queries: Array<Record<string, unknown>>
const account: NonNullable<ReturnType<typeof useAuthStore>['account']> = { id: 1, username: 'admin', full_name: '管理员', role_code: 'ADMIN', status: 'ACTIVE', skills: [], max_active_dispatch: 3, employee_no: null, phone: null, email: null, token_version: 1, manager_account_id: null, last_login_at: null, created_at: '2026-01-01' }
const technician = { ...account, id: 2, username: 'tech', full_name: '维修员', role_code: 'TECHNICIAN' as const }

enableAutoUnmount(afterEach)
beforeEach(() => {
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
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
afterEach(() => { apiClient.defaults.adapter = originalAdapter; useErrorBannerStore(pinia).clear(); useAuthStore(pinia).clearSession(); vi.restoreAllMocks(); vi.unstubAllGlobals() })

async function openAccounts() {
  const wrapper = mount(AccountAdminView, { attachTo: document.body, global: { plugins: [pinia, ArcoVue], stubs: { transition: false } } })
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

describe('account administration', () => {
  it('requests a selected account page once', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/accounts' && config.method === 'get') response.data.total = 41
      return response
    }
    const wrapper = await openAccounts()
    const count = queries.length
    await wrapper.findAll('li.arco-pagination-item').find(item => item.text() === '2')!.trigger('click')
    await flushPromises()
    expect(queries).toHaveLength(count + 1)
    expect(queries.at(-1)).toMatchObject({ page: 2 })
    wrapper.unmount()
  })

  it('adds and removes skills through the modal popup and submits the remaining value', async () => {
    const wrapper = await openAccounts()
    await wrapper.get('[data-testid="account-row-2"] button').trigger('click')
    const label = field(wrapper, '维修技能（多选）', true)
    await label.get('.arco-select').trigger('click')
    await flushPromises()
    for (const text of ['灭灯', '闪烁']) {
      const option = Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option')).find(item => item.textContent?.trim() === text && !item.closest('[style*="display: none"]'))
      expect(option).toBeDefined()
      expect(label.element.closest('[role="dialog"]')?.contains(option!)).toBe(true)
      option!.click()
      await flushPromises()
    }
    const tag = label.findAll('.arco-tag').find(item => item.text().includes('灭灯'))!
    await tag.get('.arco-tag-close-btn').trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'patch', url: '/accounts/2', body: { skills: ['FLICKERING'] } })
    wrapper.unmount()
  })

  it('cancels account edits without writing', async () => {
    const wrapper = await openAccounts()
    await wrapper.get('[data-testid="account-row-2"] button').trigger('click')
    await field(wrapper, '姓名', true).get('input').setValue('未保存')
    const dialog = wrapper.get('[role="dialog"][aria-label="编辑账号：tech"]')
    await dialog.findAll('button').find(button => button.text() === '取消')!.trigger('click')
    await flushPromises()
    expect(writes).toHaveLength(0)
    wrapper.unmount()
  })

  it('holds the reset dialog open while saving and after an API error', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let rejectReset!: (error: Error) => void
    apiClient.defaults.adapter = config => {
      if (!config.url?.endsWith('/reset-password')) return next(config)
      writes.push({ method: config.method, url: config.url, body: typeof config.data === 'string' ? JSON.parse(config.data) : config.data })
      return new Promise((_resolve, reject) => { rejectReset = reject })
    }
    const wrapper = await openAccounts()
    await wrapper.get('[data-testid="account-row-1"]').findAll('button')[1].trigger('click')
    const dialog = wrapper.get('[role="dialog"][aria-label="重置账号密码"]')
    const modal = wrapper.findAllComponents(AccessibleModal).find(component => component.props('title') === '重置账号密码')!
    await dialog.get('input[type="password"]').setValue('safe-test-password')
    const save = dialog.findAll('button').find(button => button.text() === '确认重置')!
    await save.trigger('click')
    expect(save.attributes('disabled')).toBeDefined()
    document.documentElement.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await flushPromises()
    expect(modal.props('visible')).toBe(true)
    expect(modal.emitted('update:visible') ?? []).not.toContainEqual([false])
    const backdrop = dialog.get('.arco-modal-wrapper')
    await backdrop.trigger('mousedown')
    await backdrop.trigger('click')
    await flushPromises()
    expect(modal.props('visible')).toBe(true)
    expect(modal.emitted('close') ?? []).toHaveLength(0)
    await save.trigger('click')
    expect(writes).toHaveLength(1)
    const config = { headers: new AxiosHeaders() }
    rejectReset(new AxiosError('failure', undefined, config, undefined, { data: { error: { code: 'RESET_FAILED', message: '重置失败' } }, status: 409, statusText: 'Conflict', headers: new AxiosHeaders(), config }))
    await flushPromises()
    expect(modal.props('visible')).toBe(true)
    expect((dialog.get('input[type="password"]').element as HTMLInputElement).value).toBe('safe-test-password')
    wrapper.unmount()
  })

  it('associates actual filter and editor select inputs with labels', async () => {
    const wrapper = await openAccounts()
    for (const name of ['系统角色', '账号状态']) {
      const label = field(wrapper, name)
      expect(Array.from((label.get('input').element as HTMLInputElement).labels ?? [])).toContain(label.element)
    }
    await wrapper.get('[data-testid="account-row-2"] button').trigger('click')
    for (const name of ['角色', '账号状态（禁止修改自身状态）', '维修技能（多选）']) {
      const label = field(wrapper, name, true)
      expect(Array.from((label.get('input').element as HTMLInputElement).labels ?? [])).toContain(label.element)
    }
    wrapper.unmount()
  })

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
    await field(wrapper, '系统角色').get('.arco-select').trigger('click')
    await flushPromises()
    expect(Array.from(document.querySelectorAll('.arco-select-option')).some(option => option.textContent?.includes('维修人员'))).toBe(true)
    wrapper.unmount()
  })

  it('searches accounts using combined filters and resets them', async () => {
    const wrapper = await openAccounts()
    await choose(wrapper, '系统角色', '维修人员 (TECHNICIAN)')
    await choose(wrapper, '账号状态', 'ACTIVE')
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
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let saved = { ...technician }
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.method === 'patch' && config.url === '/accounts/2') {
        const body = typeof config.data === 'string' ? JSON.parse(config.data) : config.data
        saved = { ...saved, ...body }
        response.data = saved
      }
      if (config.method === 'get' && config.url === '/accounts') response.data.items = [account, saved]
      return response
    }
    const wrapper = await openAccounts()
    const initialQueries = queries.length
    await wrapper.get('[data-testid="account-row-2"]').findAll('button')[0].trigger('click')
    await field(wrapper, '姓名', true).get('input').setValue('维修员更新')
    await wrapper.get('input[placeholder="如 EMP-001"]').setValue('EMP-123')
    await wrapper.findAll('label').find(label => label.text().includes('手机号'))!.get('input').setValue('13900000000')
    await wrapper.get('input[type="email"]').setValue('tech@example.com')
    await wrapper.get('input[type="number"]').setValue('5')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'patch', url: '/accounts/2', body: { full_name: '维修员更新', employee_no: 'EMP-123', phone: '13900000000', email: 'tech@example.com', max_active_dispatch: 5 } })
    expect(queries).toHaveLength(initialQueries + 1)
    expect(wrapper.get('[data-testid="account-row-2"]').text()).toContain('维修员更新')
    expect(wrapper.get('[data-testid="account-row-2"]').text()).toContain('EMP-123')
    expect(wrapper.get('[data-testid="account-row-2"]').text()).toContain('5')
    wrapper.unmount()
  })

  it('allows changing another account status without changing its role or username', async () => {
    const wrapper = await openAccounts()
    await wrapper.get('[data-testid="account-row-2"]').findAll('button')[0].trigger('click')
    const select = field(wrapper, '账号状态（禁止修改自身状态）', true).get('input')
    expect(select.attributes('disabled')).toBeUndefined()
    await choose(wrapper, '账号状态（禁止修改自身状态）', 'DISABLED', true)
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
    for (const invalid of ['', '2.4']) {
      await capacity.setValue(invalid)
      await capacity.trigger('blur')
      await save.trigger('click')
      expect(writes).toHaveLength(0)
    }
    await capacity.setValue('20')
    await save.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'patch', body: { max_active_dispatch: 20 } })
    wrapper.unmount()
  })

  it('validates required fields, username and password before creating an account', async () => {
    const warning = vi.spyOn(Message, 'warning')
    const wrapper = await openAccounts()
    await wrapper.findAll('button').find(button => button.text() === '新建账号')!.trigger('click')
    const save = wrapper.findAll('button').find(button => button.text() === '保存')!
    await save.trigger('click')
    expect(writes).toHaveLength(0)
    await wrapper.get('.dialog-grid > label:nth-child(3) input').setValue('新维修员')
    await wrapper.get('input[placeholder="至少 8 位"]').setValue('valid-secret-123')
    await wrapper.get('input[placeholder="小写字母/数字开头，3–64位"]').setValue('INVALID')
    await save.trigger('click')
    expect(writes).toHaveLength(0)
    expect(warning).toHaveBeenLastCalledWith('用户名须 3–64 位小写字母/数字开头，可含 _ . -')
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
    expect(field(wrapper, '账号状态（禁止修改自身状态）', true).get('input').attributes('disabled')).toBeDefined()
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
    const dialog = wrapper.get('[role="dialog"][aria-label="重置账号密码"]')
    await dialog.get('input[type="password"]').setValue('short')
    const reset = dialog.findAll('button').find(button => button.text() === '确认重置')!
    await reset.trigger('click')
    expect(writes).toHaveLength(0)
    await dialog.get('input[type="password"]').setValue('safe-test-password')
    await reset.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ url: '/accounts/1/reset-password', body: { new_password: 'safe-test-password' } })
    wrapper.unmount()
  })
})
