import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { AxiosHeaders } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import AppShell from '@/layouts/AppShell.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'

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
afterEach(() => { apiClient.defaults.adapter = originalAdapter; useAuthStore(pinia).clearSession(); vi.unstubAllGlobals() })

async function openShell() {
  const blank = { template: '<div />' }
  const router = createRouter({ history: createMemoryHistory(), routes: ['/tickets', '/tickets/:id', '/inspection/new', '/notifications', '/repairs', '/login', '/dashboard', '/admin/rules'].map(path => ({ path, component: blank })) })
  await router.push('/tickets')
  await router.isReady()
  const wrapper = mount(AppShell, { global: { plugins: [pinia, router], stubs: {
    ElTag: { template: '<span><slot /></span>' },
    ElAlert: { template: '<div><slot name="title" /><slot /></div>' },
    ElDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot name="header" /><slot /><slot name="footer" /></div>' },
  } } })
  await flushPromises()
  return { wrapper, router }
}

describe('application shell', () => {
  it('reports when all assigned regions are inactive', async () => {
    useAuthStore(pinia).scopeAuthorizations = [{ id: 5, account_id: 2, region_id: 1, region_name: '东区', scope_type: 'REPAIR', is_active: false, valid_from: '2026-01-01', valid_to: null, granted_by_account_id: null, remark: null, created_at: '2026-01-01' }]
    const { wrapper } = await openShell()
    expect(wrapper.get('[data-testid="shell-user-regions"]').text()).toBe('暂无有效授权')
    wrapper.unmount()
  })

  it('shows administrator access when no region restrictions are present', async () => {
    useAuthStore(pinia).roleCode = 'ADMIN'
    const { wrapper } = await openShell()
    expect(wrapper.get('[data-testid="shell-user-regions"]').text()).toBe('全区域管理员')
    expect(wrapper.find('[data-testid="nav-desktop-dispatch"]').exists()).toBe(true)
    wrapper.unmount()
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
    wrapper.unmount()
  })

  it('opens a duplicate-ticket link and clears the banner', async () => {
    const { wrapper, router } = await openShell()
    useErrorBannerStore(pinia).showFromApiError({ httpStatus: 409, error: { code: 'DUPLICATE_ACTIVE_TICKET', message: '重复', details: { existing_ticket_id: 5, existing_ticket_no: 'T-5' }, request_id: 'req' } })
    await flushPromises()
    await wrapper.get('[data-testid="conflict-existing-workorder-link"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/tickets/5')
    expect(useErrorBannerStore(pinia).banner).toBeNull()
    wrapper.unmount()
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
    wrapper.unmount()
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
    wrapper.unmount()
  })
})
