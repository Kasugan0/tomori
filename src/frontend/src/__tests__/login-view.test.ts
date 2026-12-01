import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ArcoVue from '@arco-design/web-vue'
import { flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosAdapter, type AxiosResponse } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import LoginView from '@/views/auth/LoginView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'

const originalAdapter = apiClient.defaults.adapter
const account = { id: 1, username: 'inspector', role_code: 'INSPECTOR' }

function adapter(status: number): AxiosAdapter {
  return async (config) => {
    const data = config.url === '/auth/me'
      ? { account, role_code: 'INSPECTOR', scope_authorizations: [] }
      : status === 200
        ? { access_token: 'session-token', account }
        : { error: { code: 'TOKEN_INVALID', message: '账号或密码错误' } }
    const response: AxiosResponse = { data, status, statusText: String(status), headers: new AxiosHeaders(), config }
    if (status !== 200) throw new AxiosError('unauthorized', undefined, config, undefined, response)
    return response
  }
}

async function mountLogin(redirect?: string) {
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [
      { path: '/login', component: LoginView },
      { path: '/inspection/new', component: { template: '<div>inspection</div>' } },
      { path: '/tickets', component: { template: '<div>tickets</div>' } },
    ],
  })
  await router.push({ path: '/login', query: redirect ? { redirect } : {} })
  await router.isReady()
  const wrapper = mount(LoginView, { global: { plugins: [pinia, router, ArcoVue] } })
  return { wrapper, router }
}

beforeEach(() => {
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  sessionStorage.clear()
  useAuthStore(pinia).clearSession()
})
afterEach(() => { apiClient.defaults.adapter = originalAdapter; vi.unstubAllGlobals() })

describe('login form', () => {
  it.each(['https://example.org/path', '//example.org/path', 'tickets'])('ignores unsafe or nonlocal login redirect %s', async redirect => {
    apiClient.defaults.adapter = adapter(200)
    const { wrapper, router } = await mountLogin(redirect)
    await wrapper.get('[data-testid="auth-username-input"]').setValue('inspector')
    await wrapper.get('[data-testid="auth-password-input"]').setValue('password')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/inspection/new')
    expect(useAuthStore(pinia).roleCode).toBe('INSPECTOR')
    wrapper.unmount()
  })

  it('requires a nonblank username and password', async () => {
    const { wrapper } = await mountLogin()
    const submit = wrapper.get('[data-testid="auth-login-submit"]')
    expect(submit.attributes('disabled')).toBeDefined()
    await wrapper.get('[data-testid="auth-username-input"]').setValue('  ')
    await wrapper.get('[data-testid="auth-password-input"]').setValue('password')
    expect(submit.attributes('disabled')).toBeDefined()
    await wrapper.get('[data-testid="auth-username-input"]').setValue('inspector')
    expect(submit.attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('shows a rejected login and leaves the session empty', async () => {
    apiClient.defaults.adapter = adapter(401)
    const { wrapper, router } = await mountLogin()
    await wrapper.get('[data-testid="auth-username-input"]').setValue('inspector')
    await wrapper.get('[data-testid="auth-password-input"]').setValue('bad')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get('[data-testid="auth-login-error"]').attributes('data-code')).toBe('TOKEN_INVALID')
    expect(router.currentRoute.value.path).toBe('/login')
    expect(useAuthStore(pinia).token).toBeNull()
    wrapper.unmount()
  })

  it('uses a safe local redirect after a successful login', async () => {
    apiClient.defaults.adapter = adapter(200)
    const { wrapper, router } = await mountLogin('/tickets')
    await wrapper.get('[data-testid="auth-username-input"]').setValue(' inspector ')
    await wrapper.get('[data-testid="auth-password-input"]').setValue('password')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/tickets')
    expect(useAuthStore(pinia).roleCode).toBe('INSPECTOR')
    wrapper.unmount()
  })
})
