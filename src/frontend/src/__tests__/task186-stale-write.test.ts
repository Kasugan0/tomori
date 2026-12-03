import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ArcoVue from '@arco-design/web-vue'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import TicketDetailView from '@/views/tickets/TicketDetailView.vue'
import { can } from '@/features/tickets/actions'
import { apiClient } from '@/shared/api'
import type { AuthMeOut } from '@/shared/types'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useTicketsStore } from '@/stores/tickets'

let originalAdapter: typeof apiClient.defaults.adapter
let savedAuth: ReturnType<typeof useAuthStore>['$state']
let savedBanner: ReturnType<typeof useErrorBannerStore>['$state']
let savedStorage: Array<[string, string]>
let savedTitle: string

enableAutoUnmount(afterEach)
beforeEach(() => {
  originalAdapter = apiClient.defaults.adapter
  savedAuth = { ...useAuthStore(pinia).$state }
  savedBanner = { ...useErrorBannerStore(pinia).$state }
  savedStorage = Array.from({ length: sessionStorage.length }, (_, index) => {
    const key = sessionStorage.key(index)!
    return [key, sessionStorage.getItem(key)!]
  })
  savedTitle = document.title
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
  const auth = useAuthStore(pinia)
  auth.clearSession()
  auth.token = 'token'
})

afterEach(() => {
  try {
    useAuthStore(pinia).clearSession()
    Object.assign(useAuthStore(pinia).$state, savedAuth)
    Object.assign(useErrorBannerStore(pinia).$state, savedBanner)
  } finally {
    apiClient.defaults.adapter = originalAdapter
    sessionStorage.clear()
    savedStorage.forEach(([key, value]) => sessionStorage.setItem(key, value))
    document.title = savedTitle
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  }
})

describe('ticket detail writes after refresh', () => {
  it.each([true, false])('handles a second draft save when refresh failure is %s', async rejectRefresh => {
    const calls: Array<{ method: string | undefined, url: string }> = []
    const detail = { id: 5, ticket_no: 'T-5', title: '路灯损坏', description: '现场', status: 'AI_CANDIDATE_PENDING', priority: 'P2', fault_type: 'LAMP_OUT', reporter_account_id: 1, lighting_point_id: 2, region_id: 1, rework_count: 0, is_sla_overdue: false, evidences: [], rework_orders: [], repair_processes: [], dispatches: [], acceptances: [], timeline: [], created_at: '2026-01-01T00:00:00Z' }
    const me: AuthMeOut = {
      account: {
        id: detail.reporter_account_id,
        username: 'inspector',
        full_name: '巡查员',
        employee_no: null,
        phone: null,
        email: null,
        status: 'ACTIVE',
        role_code: 'INSPECTOR',
        skills: [],
        max_active_dispatch: 0,
        token_version: 1,
        manager_account_id: null,
        last_login_at: null,
        created_at: detail.created_at,
      },
      role_code: 'INSPECTOR',
      scope_authorizations: [{
        id: 1,
        account_id: detail.reporter_account_id,
        region_id: detail.region_id,
        scope_type: 'INSPECT',
        is_active: true,
        valid_from: detail.created_at,
        valid_to: null,
        granted_by_account_id: null,
        remark: null,
        created_at: detail.created_at,
      }],
    }
    apiClient.defaults.adapter = async config => {
      const url = config.url ?? ''
      calls.push({ method: config.method, url })
      if (url === '/auth/me' && config.method === 'get') {
        return { data: me, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
      }
      if (url === '/tickets/5' && config.method === 'get' && rejectRefresh && calls.some(call => call.method === 'patch' && call.url === url)) {
        const response: AxiosResponse = { data: { error: { code: 'SERVER_ERROR', message: '详情刷新失败' } }, status: 500, statusText: 'Error', headers: new AxiosHeaders(), config }
        throw new AxiosError('failed', undefined, config, undefined, response)
      }
      const data = url === '/health' ? { upload_limits: { max_file_bytes: 15 * 1024 * 1024, max_files: 10, ai_request_timeout_ms: 690000 } } : detail
      return { data, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const auth = useAuthStore(pinia)
    await auth.loadMe()
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/tickets/:ticketId', component: TicketDetailView },
      { path: '/tickets', component: { template: '<div />' } },
      { path: '/inspection/new', component: { template: '<div />' } },
    ] })
    await router.push('/tickets/5')
    await router.isReady()
    const wrapper = mount(TicketDetailView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    const save = wrapper.findAll('button').find(button => button.text() === '保存草稿修改')
    expect(save).toBeDefined()
    await save!.trigger('click')
    await flushPromises()
    const store = useTicketsStore(pinia)
    expect(store.detail?.status).toBe('AI_CANDIDATE_PENDING')
    expect(can('confirm', store.detail, {
      id: auth.account!.id,
      role_code: auth.roleCode,
      scope_authorizations: auth.scopeAuthorizations,
    })).toBe(true)
    expect(store.staleTicketIds.includes(5)).toBe(rejectRefresh)
    expect(calls.filter(call => call.method === 'patch' && call.url === '/tickets/5')).toHaveLength(1)
    expect(calls.filter(call => call.method === 'get' && call.url === '/tickets/5')).toHaveLength(2)

    const countBeforeRetry = calls.length
    const { setupState: handler } = wrapper.vm.$ as unknown as { setupState: { handleSaveDraft: () => Promise<void> } }
    await handler.handleSaveDraft()
    await flushPromises()
    if (rejectRefresh) {
      expect(calls).toHaveLength(countBeforeRetry)
    } else {
      expect(calls.filter(call => call.method === 'patch' && call.url === '/tickets/5')).toHaveLength(2)
      expect(calls.length).toBeGreaterThan(countBeforeRetry)
    }
  })
})
