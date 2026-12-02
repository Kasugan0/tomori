import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ArcoVue from '@arco-design/web-vue'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { router } from '@/router'
import ForbiddenView from '@/views/fallback/ForbiddenView.vue'
import NotFoundView from '@/views/fallback/NotFoundView.vue'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'

let savedTitle: string
let scrollToSpy: { mockRestore: () => void }

enableAutoUnmount(afterEach)

beforeEach(() => {
  savedTitle = document.title
  scrollToSpy = vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
  sessionStorage.clear()
  useAuthStore(pinia).clearSession()
})

afterEach(async () => {
  useAuthStore(pinia).clearSession()
  sessionStorage.clear()
  try {
    await router.replace('/login')
    await flushPromises()
  } finally {
    useErrorBannerStore(pinia).clear()
    document.title = savedTitle
    scrollToSpy.mockRestore()
  }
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
    const wrapper = mount(ForbiddenView, { global: { plugins: [pinia, router, ArcoVue] } })
    expect(wrapper.get('[data-testid="forbidden-page"]').text()).toContain('/dispatch?tab=active')
  })

  it('hides the denied destination when from is missing', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'TECHNICIAN'
    auth.meLoaded = true
    await routerAt('/403')
    const wrapper = mount(ForbiddenView, { global: { plugins: [pinia, router, ArcoVue] } })
    expect(wrapper.text()).not.toContain('受限目标路径')
  })

  it('shows the first denied destination when from is repeated', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'TECHNICIAN'
    auth.meLoaded = true
    await routerAt('/403?from=%2Fdispatch&from=%2Fdashboard')
    const wrapper = mount(ForbiddenView, { global: { plugins: [pinia, router, ArcoVue] } })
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
    const wrapper = mount(NotFoundView, { global: { plugins: [pinia, router, ArcoVue] } })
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
    const wrapper = mount(ForbiddenView, { global: { plugins: [pinia, router, ArcoVue] } })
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
    const wrapper = mount(NotFoundView, { global: { plugins: [pinia, router, ArcoVue] } })
    expect(wrapper.get('h1').text()).toBe('页面不存在')
    expect(wrapper.text()).toContain('/missing?foo=1')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/login')
  })
})
