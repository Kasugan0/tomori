import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ArcoVue from '@arco-design/web-vue'
import { flushPromises, mount } from '@vue/test-utils'
import { router } from '@/router'
import ForbiddenView from '@/views/fallback/ForbiddenView.vue'
import NotFoundView from '@/views/fallback/NotFoundView.vue'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'

let savedTitle: string
let savedPath: string
let savedAuth: ReturnType<typeof useAuthStore>['$state']
let savedBanner: ReturnType<typeof useErrorBannerStore>['$state']
let savedStorage: Array<[string, string]>
let scrollToSpy: { mockRestore: () => void }
const wrappers: Array<{ unmount: () => void }> = []

function track<T extends { unmount: () => void }>(wrapper: T): T {
  wrappers.push(wrapper)
  return wrapper
}

beforeEach(() => {
  savedTitle = document.title
  savedPath = router.currentRoute.value.fullPath
  savedAuth = { ...useAuthStore(pinia).$state }
  savedBanner = { ...useErrorBannerStore(pinia).$state }
  savedStorage = Array.from({ length: sessionStorage.length }, (_, index) => {
    const key = sessionStorage.key(index)!
    return [key, sessionStorage.getItem(key)!] as [string, string]
  })
  scrollToSpy = vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
  sessionStorage.clear()
  useAuthStore(pinia).clearSession()
})

afterEach(async () => {
  const errors: unknown[] = []
  const attempt = (action: () => void) => {
    try { action() } catch (error) { errors.push(error) }
  }
  wrappers.splice(0).forEach(wrapper => attempt(() => wrapper.unmount()))
  try {
    const auth = useAuthStore(pinia)
    auth.$patch(savedAuth)
    if (auth.isAuthenticated) auth.meLoaded = true
    await router.replace(savedPath)
    await flushPromises()
  } catch (error) {
    errors.push(error)
  }
  attempt(() => useAuthStore(pinia).$patch(savedAuth))
  attempt(() => useErrorBannerStore(pinia).$patch(savedBanner))
  attempt(() => {
    sessionStorage.clear()
    savedStorage.forEach(([key, value]) => sessionStorage.setItem(key, value))
  })
  attempt(() => { document.title = savedTitle })
  attempt(() => scrollToSpy.mockRestore())
  if (errors.length) throw new AggregateError(errors, 'fallback test cleanup failed')
})

async function routerAt(path: string) {
  await router.push(path)
  await router.isReady()
  return router
}

describe('fallback pages', () => {
  it('redirects anonymous access to 403 through the production guard', async () => {
    await routerAt('/403?from=%2Fdispatch')
    expect(router.currentRoute.value.path).toBe('/login')
    expect(router.currentRoute.value.query.redirect).toBe('/403?from=%2Fdispatch')
  })

  it('redirects a forbidden role to 403 with the requested destination', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'TECHNICIAN'
    auth.meLoaded = true
    await routerAt('/dispatch?tab=active')
    expect(router.currentRoute.value.path).toBe('/403')
    expect(router.currentRoute.value.query.from).toBe('/dispatch?tab=active')
    const wrapper = track(mount(ForbiddenView, { global: { plugins: [pinia, router, ArcoVue] } }))
    expect(wrapper.get('[data-testid="forbidden-page"]').text()).toContain('/dispatch?tab=active')
  })

  it('hides the denied destination when from is missing', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'TECHNICIAN'
    auth.meLoaded = true
    await routerAt('/403')
    const wrapper = track(mount(ForbiddenView, { global: { plugins: [pinia, router, ArcoVue] } }))
    expect(wrapper.text()).not.toContain('受限目标路径')
  })

  it('shows the first denied destination when from is repeated', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'TECHNICIAN'
    auth.meLoaded = true
    await routerAt('/403?from=%2Fdispatch&from=%2Fdashboard')
    const wrapper = track(mount(ForbiddenView, { global: { plugins: [pinia, router, ArcoVue] } }))
    expect(wrapper.get('[data-testid="forbidden-page"]').text()).toContain('/dispatch')
    expect(wrapper.get('[data-testid="forbidden-page"]').text()).not.toContain('/dashboard')
  })

  it('sends an authenticated user from a missing URL to their home', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'TECHNICIAN'
    auth.meLoaded = true
    await routerAt('/missing?foo=1')
    expect(router.currentRoute.value.name).toBe('not-found')
    const wrapper = track(mount(NotFoundView, { global: { plugins: [pinia, router, ArcoVue] } }))
    expect(wrapper.text()).toContain('/missing?foo=1')
    expect(wrapper.get('button').text()).toContain('返回工作台首页')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/repairs')
  })

  it('shows the denied destination and returns the role to its own home', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'TECHNICIAN'
    auth.meLoaded = true
    const router = await routerAt('/403?from=%2Fdispatch')
    const wrapper = track(mount(ForbiddenView, { global: { plugins: [pinia, router, ArcoVue] } }))
    expect(wrapper.get('h1').text()).toBe('当前账号无权访问该页面')
    expect(wrapper.get('[data-testid="forbidden-page"]').text()).toContain('/dispatch')
    expect(wrapper.text()).toContain('TECHNICIAN')
    await wrapper.get('[data-testid="forbidden-back-btn"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/repairs')
  })

  it('shows the requested missing URL and sends anonymous users to login', async () => {
    const router = await routerAt('/missing?foo=1')
    expect(router.currentRoute.value.name).toBe('not-found')
    const wrapper = track(mount(NotFoundView, { global: { plugins: [pinia, router, ArcoVue] } }))
    expect(wrapper.get('h1').text()).toBe('页面不存在')
    expect(wrapper.text()).toContain('/missing?foo=1')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/login')
  })
})
