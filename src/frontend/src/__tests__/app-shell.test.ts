import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders } from 'axios'
import ArcoVue from '@arco-design/web-vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import AppShell from '@/layouts/AppShell.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'

enableAutoUnmount(afterEach)

const originalAdapter = apiClient.defaults.adapter
let desktop = true
let calls: Array<{ url: string | undefined, body: unknown }>
beforeEach(() => {
  desktop = true
  calls = []
  vi.stubGlobal('matchMedia', () => ({ matches: desktop, addEventListener() {}, removeEventListener() {} }))
  const auth = useAuthStore(pinia)
  auth.clearSession()
  auth.token = 'token'
  auth.roleCode = 'INSPECTOR'
  useErrorBannerStore(pinia).clear()
  apiClient.defaults.adapter = async config => {
    calls.push({ url: config.url, body: typeof config.data === 'string' ? JSON.parse(config.data) : config.data })
    return { data: {}, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
})
afterEach(() => { apiClient.defaults.adapter = originalAdapter; useAuthStore(pinia).clearSession(); useErrorBannerStore(pinia).clear(); vi.restoreAllMocks(); vi.unstubAllGlobals() })

async function openShell() {
  const blank = { template: '<div />' }
  const router = createRouter({ history: createMemoryHistory(), routes: ['/tickets', '/tickets/:id', '/inspection/new', '/notifications', '/repairs', '/login', '/dashboard', '/admin/rules'].map(path => ({ path, component: blank })) })
  await router.push('/tickets')
  await router.isReady()
  const wrapper = mount(AppShell, { global: { plugins: [pinia, router], stubs: {
    ATag: { template: '<span><slot /></span>' },
    AAlert: { template: '<div><slot name="title" /><slot /></div>' },
    AModal: { props: ['visible'], template: '<div v-if="visible"><slot name="title" /><slot /><slot name="footer" /></div>' },
    AInputPassword: { props: ['modelValue', 'disabled', 'placeholder'], emits: ['update:modelValue'], template: '<input :value="modelValue" :disabled="disabled" :placeholder="placeholder" @input="$emit(\'update:modelValue\', $event.target.value)" />' },
    AButton: { props: ['disabled'], template: '<button :disabled="disabled"><slot /></button>' },
  } } })
  await flushPromises()
  return { wrapper, router }
}

describe('application shell', () => {
  it('opens the real password modal and returns focus after cancellation', async () => {
    vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/tickets', component: { template: '<div />' } }] })
    await router.push('/tickets')
    await router.isReady()
    const wrapper = mount(AppShell, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    const trigger = wrapper.findAll('button').find(button => button.text() === '修改密码')!
    ;(trigger.element as HTMLButtonElement).focus()
    await trigger.trigger('click')
    const modal = wrapper.findComponent(AccessibleModal)
    const dialog = document.querySelector('[role="dialog"][aria-label="修改登录密码"]')!
    expect(dialog).not.toBeNull()
    await vi.waitFor(() => expect(dialog.contains(document.activeElement)).toBe(true))
    const cancel = Array.from(dialog.querySelectorAll('button')).find(button => button.textContent?.trim() === '取消')!
    expect(cancel).toBeDefined()
    cancel.click()
    await vi.waitFor(() => expect(modal.emitted('close')).toHaveLength(1))
    expect(document.activeElement).toBe(trigger.element)
    expect(useAuthStore(pinia).token).toBe('token')
  })

  it('keeps the real password dialog open during a pending write despite Escape and mask clicks', async () => {
    vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
    let rejectChange!: (error: Error) => void
    let writes = 0
    apiClient.defaults.adapter = () => { writes++; return new Promise((_resolve, reject) => { rejectChange = reject }) }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/tickets', component: { template: '<div />' } }] })
    await router.push('/tickets')
    await router.isReady()
    const wrapper = mount(AppShell, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false }, config: { errorHandler: () => {} } } })
    await wrapper.findAll('button').find(button => button.text() === '修改密码')!.trigger('click')
    await wrapper.get('input[placeholder="请输入原密码"]').setValue('old-pass')
    await wrapper.get('input[placeholder="请输入新密码"]').setValue('new-password')
    const dialog = wrapper.get('[role="dialog"][aria-label="修改登录密码"]')
    const save = dialog.findAll('button').find(button => button.text() === '确认修改')!
    await save.trigger('click')
    expect(save.attributes('disabled')).toBeDefined()
    expect(dialog.findAll('button').find(button => button.text() === '取消')!.attributes('disabled')).toBeDefined()
    const modal = wrapper.findComponent(AccessibleModal)
    document.documentElement.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await flushPromises()
    expect(modal.props('visible')).toBe(true)
    expect(modal.emitted('update:visible') ?? []).not.toContainEqual([false])
    const backdrop = dialog.get('.arco-modal-wrapper')
    await backdrop.trigger('mousedown')
    await backdrop.trigger('click')
    await flushPromises()
    expect(modal.props('visible')).toBe(true)
    expect(modal.emitted('update:visible') ?? []).not.toContainEqual([false])
    expect(modal.emitted('close') ?? []).toHaveLength(0)
    await save.trigger('click')
    expect(writes).toBe(1)
    expect(dialog.attributes('style') ?? '').not.toContain('display: none')
    expect(useAuthStore(pinia).token).toBe('token')
    rejectChange(new Error('write failed'))
    await flushPromises()
    expect(useAuthStore(pinia).token).toBe('token')
    expect(dialog.find('input[placeholder="请输入原密码"]').exists()).toBe(true)
  })

  it('preserves the session and shows the error for an incorrect old secret', async () => {
    apiClient.defaults.adapter = async config => {
      const response = { data: { error: { code: 'INVALID_CREDENTIALS', message: '原密码错误' } }, status: 401, statusText: 'Unauthorized', headers: new AxiosHeaders(), config }
      throw new AxiosError('unauthorized', undefined, config, undefined, response)
    }
    const { wrapper, router } = await openShell()
    await wrapper.findAll('button').find(button => button.text() === '修改密码')!.trigger('click')
    await wrapper.get('input[placeholder="请输入原密码"]').setValue('wrong-secret')
    await wrapper.get('input[placeholder="请输入新密码"]').setValue('new-secret-123')
    await wrapper.findAll('button').find(button => button.text() === '确认修改')!.trigger('click')
    await flushPromises()
    expect(useAuthStore(pinia).token).toBe('token')
    expect(router.currentRoute.value.path).toBe('/tickets')
    expect(wrapper.find('input[placeholder="请输入原密码"]').exists()).toBe(true)
    expect(document.body.textContent).toContain('原密码错误')
  })

  it.each(['TOKEN_INVALID', 'TOKEN_EXPIRED'])('clears the session when changing the secret returns %s', async code => {
    apiClient.defaults.adapter = async config => {
      const response = { data: { error: { code, message: '登录已失效' } }, status: 401, statusText: 'Unauthorized', headers: new AxiosHeaders(), config }
      throw new AxiosError('unauthorized', undefined, config, undefined, response)
    }
    const { wrapper, router } = await openShell()
    await wrapper.findAll('button').find(button => button.text() === '修改密码')!.trigger('click')
    await wrapper.get('input[placeholder="请输入原密码"]').setValue('old-secret')
    await wrapper.get('input[placeholder="请输入新密码"]').setValue('new-secret-123')
    await wrapper.findAll('button').find(button => button.text() === '确认修改')!.trigger('click')
    await flushPromises()
    expect(useAuthStore(pinia).token).toBeNull()
    expect(router.currentRoute.value.path).toBe('/login')
    expect(document.body.textContent).toContain('登录已失效')
  })

  it('navigates to login after a failed logout clears local credentials', async () => {
    apiClient.defaults.adapter = async config => {
      const response = { data: {}, status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(), config }
      throw new AxiosError('unavailable', undefined, config, undefined, response)
    }
    const { wrapper, router } = await openShell()
    await wrapper.get('[data-testid="auth-logout-btn"]').trigger('click')
    await flushPromises()
    expect(useAuthStore(pinia).token).toBeNull()
    expect(router.currentRoute.value.path).toBe('/login')
    expect(document.body.textContent).toContain('退出请求失败')
  })

  it('shows localized scope permissions', async () => {
    useAuthStore(pinia).scopeAuthorizations = [{ id: 5, account_id: 2, region_id: 1, region_name: '东区', scope_type: 'REPAIR', is_active: true, valid_from: '2026-01-01', valid_to: null, granted_by_account_id: null, remark: null, created_at: '2026-01-01' }]
    const { wrapper } = await openShell()
    expect(wrapper.get('[data-testid="shell-user-regions"]').text()).toContain('维修接单权')
  })

  it('reports when all assigned regions are inactive', async () => {
    useAuthStore(pinia).scopeAuthorizations = [{ id: 5, account_id: 2, region_id: 1, region_name: '东区', scope_type: 'REPAIR', is_active: false, valid_from: '2026-01-01', valid_to: null, granted_by_account_id: null, remark: null, created_at: '2026-01-01' }]
    const { wrapper } = await openShell()
    expect(wrapper.get('[data-testid="shell-user-regions"]').text()).toBe('暂无有效授权')
  })

  it('shows administrator access when no region restrictions are present', async () => {
    useAuthStore(pinia).roleCode = 'ADMIN'
    const { wrapper } = await openShell()
    expect(wrapper.get('[data-testid="shell-user-regions"]').text()).toBe('全区域管理员')
    expect(wrapper.find('[data-testid="nav-desktop-dispatch"]').exists()).toBe(true)
  })

  it('shows role-specific desktop navigation and clears the error banner on navigation', async () => {
    const { wrapper, router } = await openShell()
    expect(wrapper.find('[data-testid="nav-desktop-inspection"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="nav-desktop-dispatch"]').exists()).toBe(false)
    useErrorBannerStore(pinia).showFromApiError({ httpStatus: 500, error: { code: 'SERVER_ERROR', message: '出错', details: null, request_id: 'req' } })
    await flushPromises()
    expect(wrapper.get('[data-testid="error-banner-code"]').text()).toBe('SERVER_ERROR')
    await wrapper.get('[data-testid="error-banner-close"]').trigger('click')
    expect(useErrorBannerStore(pinia).banner).toBeNull()
    useErrorBannerStore(pinia).showFromApiError({ httpStatus: 500, error: { code: 'SERVER_ERROR', message: '出错', details: null, request_id: 'req' } })
    await wrapper.get('[data-testid="nav-desktop-inspection"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/inspection/new')
    expect(useErrorBannerStore(pinia).banner).toBeNull()
  })

  it('opens a duplicate-ticket link and clears the banner', async () => {
    const { wrapper, router } = await openShell()
    useErrorBannerStore(pinia).showFromApiError({ httpStatus: 409, error: { code: 'DUPLICATE_ACTIVE_TICKET', message: '重复', details: { existing_ticket_id: 5, existing_ticket_no: 'T-5' }, request_id: 'req' } })
    await flushPromises()
    await wrapper.get('[data-testid="conflict-existing-workorder-link"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/tickets/5')
    expect(useErrorBannerStore(pinia).banner).toBeNull()
  })

  it('requires both passwords and signs out after a successful change', async () => {
    const { wrapper, router } = await openShell()
    await wrapper.findAll('button').find(button => button.text() === '修改密码')!.trigger('click')
    const submit = wrapper.findAll('button').find(button => button.text() === '确认修改')!
    expect(submit.attributes('disabled')).toBeDefined()
    await wrapper.get('input[placeholder="请输入原密码"]').setValue('old-test-password')
    await wrapper.get('input[placeholder="请输入新密码"]').setValue('new-test-password')
    expect(submit.attributes('disabled')).toBeUndefined()
    await submit.trigger('click')
    await flushPromises()
    expect(calls.find(call => call.url === '/auth/change-password')?.body).toEqual({ old_password: 'old-test-password', new_password: 'new-test-password' })
    expect(useAuthStore(pinia).token).toBeNull()
    expect(router.currentRoute.value.path).toBe('/login')
  })

  it('keeps the session and form after a password change fails', async () => {
    let rejectChange!: (error: Error) => void
    apiClient.defaults.adapter = () => new Promise((_resolve, reject) => { rejectChange = reject })
    const { wrapper, router } = await openShell()
    const errorHandler = vi.fn()
    wrapper.vm.$.appContext.config.errorHandler = errorHandler
    await wrapper.findAll('button').find(button => button.text() === '修改密码')!.trigger('click')
    await wrapper.get('input[placeholder="请输入原密码"]').setValue('old-test-password')
    await wrapper.get('input[placeholder="请输入新密码"]').setValue('new-test-password')
    const submit = wrapper.findAll('button').find(button => button.text() === '确认修改')!
    await submit.trigger('click')
    expect(submit.attributes('disabled')).toBeDefined()
    expect(useAuthStore(pinia).token).toBe('token')
    rejectChange(new Error('change failed'))
    await flushPromises()
    expect(errorHandler).not.toHaveBeenCalled()
    expect(useAuthStore(pinia).token).toBe('token')
    expect(router.currentRoute.value.path).toBe('/tickets')
    expect((wrapper.get('input[placeholder="请输入原密码"]').element as HTMLInputElement).value).toBe('old-test-password')
    expect(submit.attributes('disabled')).toBeUndefined()
  })

  it('shows the technician mobile navigation and expanded menu', async () => {
    desktop = false
    useAuthStore(pinia).roleCode = 'TECHNICIAN'
    useAuthStore(pinia).scopeAuthorizations = [{ id: 5, account_id: 2, region_id: 1, region_name: '东区', scope_type: 'REPAIR', is_active: true, valid_from: '2026-01-01', valid_to: null, granted_by_account_id: null, remark: null, created_at: '2026-01-01' }]
    const { wrapper, router } = await openShell()
    expect(wrapper.find('[data-testid="nav-mobile-repairs"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="nav-mobile-inspection"]').exists()).toBe(false)
    await wrapper.get('[data-testid="nav-mobile-more"]').trigger('click')
    expect(wrapper.get('#mobile-more-menu').text()).toContain('我的维修')
    expect(wrapper.get('#mobile-more-menu').text()).toContain('东区')
    await wrapper.findAll('button').find(button => button.text() === '关闭')!.trigger('click')
    expect(wrapper.find('#mobile-more-menu').exists()).toBe(false)
    await wrapper.get('[data-testid="nav-mobile-more"]').trigger('click')
    await wrapper.get('#mobile-more-menu').findAll('button').find(button => button.text() === '我的维修')!.trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/repairs')
    expect(wrapper.find('#mobile-more-menu').exists()).toBe(false)
    await wrapper.get('[data-testid="nav-mobile-more"]').trigger('click')
    await wrapper.get('[data-testid="auth-logout-btn"]').trigger('click')
    await flushPromises()
    expect(calls.some(call => call.url === '/auth/logout')).toBe(true)
    expect(useAuthStore(pinia).token).toBeNull()
    expect(router.currentRoute.value.path).toBe('/login')
  })
})
