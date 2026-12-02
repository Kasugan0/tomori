import { afterEach, describe, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { apiClient, registerUnauthorizedHandler } from '@/shared/api'
import { useAuthStore } from '@/stores/auth'
import { pinia } from '@/stores/pinia'
import { router } from '@/router'

const originalAdapter = apiClient.defaults.adapter
afterEach(() => {
  apiClient.defaults.adapter = originalAdapter
  registerUnauthorizedHandler(() => {})
  useAuthStore(pinia).clearSession()
  const appElement = document.querySelector('#app') as (Element & { __vue_app__?: { unmount: () => void } }) | null
  appElement?.__vue_app__?.unmount()
  vi.unstubAllGlobals()
  document.body.innerHTML = ''
})

describe('application startup', () => {
  it('mounts the app and redirects to login on an expired session', async () => {
    vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
    document.body.innerHTML = '<div id="app"></div>'
    const auth = useAuthStore(pinia)
    auth.clearSession()
    await router.push('/missing-page')
    await import('@/main')
    await router.isReady()
    await flushPromises()
    expect(document.querySelector('#app')?.textContent).toContain('页面不存在')
    auth.token = 'expired-token'
    apiClient.defaults.adapter = async config => {
      const response: AxiosResponse = { data: { error: { code: 'UNAUTHORIZED', message: '会话已过期' } }, status: 401, statusText: 'Unauthorized', headers: new AxiosHeaders(), config }
      throw new AxiosError('expired', undefined, config, undefined, response)
    }
    await expect(apiClient.get('/notifications')).rejects.toMatchObject({ httpStatus: 401 })
    await flushPromises()
    expect(auth.token).toBeNull()
    await vi.waitFor(() => expect(router.currentRoute.value.path).toBe('/login'))
    expect(router.currentRoute.value.query.redirect).toBe('/missing-page')
  })
})
