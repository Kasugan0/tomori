import { beforeEach, describe, expect, it } from 'vitest'
import ArcoVue from '@arco-design/web-vue'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import ForbiddenView from '@/views/fallback/ForbiddenView.vue'
import NotFoundView from '@/views/fallback/NotFoundView.vue'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'

beforeEach(() => {
  sessionStorage.clear()
  useAuthStore(pinia).clearSession()
})

async function routerAt(path: string) {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/403', component: ForbiddenView },
    { path: '/missing', component: NotFoundView },
    { path: '/login', component: { template: '<div />' } },
    { path: '/repairs', component: { template: '<div />' } },
  ] })
  await router.push(path)
  await router.isReady()
  return router
}

describe('fallback pages', () => {
  it('shows the denied destination and returns the role to its own home', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    auth.roleCode = 'TECHNICIAN'
    const router = await routerAt('/403?from=%2Fdispatch')
    const wrapper = mount(ForbiddenView, { global: { plugins: [pinia, router, ArcoVue] } })
    expect(wrapper.get('h1').text()).toBe('当前账号无权访问该页面')
    expect(wrapper.get('[data-testid="forbidden-page"]').text()).toContain('/dispatch')
    expect(wrapper.text()).toContain('TECHNICIAN')
    await wrapper.get('[data-testid="forbidden-back-btn"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/repairs')
    wrapper.unmount()
  })

  it('shows the requested missing URL and sends anonymous users to login', async () => {
    const router = await routerAt('/missing?foo=1')
    const wrapper = mount(NotFoundView, { global: { plugins: [pinia, router, ArcoVue] } })
    expect(wrapper.get('h1').text()).toBe('页面不存在')
    expect(wrapper.text()).toContain('/missing?foo=1')
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/login')
    wrapper.unmount()
  })
})
