import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { apiClient } from '@/shared/api'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { pinia } from '@/stores/pinia'
import { router } from '@/router'

let originalAdapter: typeof apiClient.defaults.adapter
let savedAuth: ReturnType<typeof useAuthStore>['$state']
let savedBanner: ReturnType<typeof useErrorBannerStore>['$state']
let savedStorage: Array<[string, string]>
let savedPath: string
let savedTitle: string
let savedBody: Node[]

beforeEach(() => {
  originalAdapter = apiClient.defaults.adapter
  savedAuth = { ...useAuthStore(pinia).$state }
  savedBanner = { ...useErrorBannerStore(pinia).$state }
  savedStorage = Array.from({ length: sessionStorage.length }, (_, index) => {
    const key = sessionStorage.key(index)!
    return [key, sessionStorage.getItem(key)!] as [string, string]
  })
  savedPath = router.currentRoute.value.fullPath
  savedTitle = document.title
  savedBody = Array.from(document.body.childNodes)
})

afterEach(async () => {
  try {
    const appElement = document.querySelector('#app') as (Element & { __vue_app__?: { unmount: () => void } }) | null
    appElement?.__vue_app__?.unmount()
    const auth = useAuthStore(pinia)
    Object.assign(auth.$state, savedAuth)
    if (auth.isAuthenticated) auth.meLoaded = true
    await router.replace(savedPath)
    await flushPromises()
  } finally {
    Object.assign(useAuthStore(pinia).$state, savedAuth)
    Object.assign(useErrorBannerStore(pinia).$state, savedBanner)
    sessionStorage.clear()
    savedStorage.forEach(([key, value]) => sessionStorage.setItem(key, value))
    document.title = savedTitle
    document.body.replaceChildren(...savedBody)
    vi.unstubAllGlobals()
    apiClient.defaults.adapter = originalAdapter
  }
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
