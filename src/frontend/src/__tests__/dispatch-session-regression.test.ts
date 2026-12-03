import { webcrypto } from 'node:crypto'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ArcoVue from '@arco-design/web-vue'
import { AxiosHeaders } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import { confirmAction } from '@/shared/confirm'
import DispatchBoardView from '@/views/dispatch/DispatchBoardView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useMetadataStore } from '@/stores/metadata'
import { useTicketsStore } from '@/stores/tickets'
import { useErrorBannerStore } from '@/stores/errorBanner'

vi.mock('@/shared/confirm', () => ({ confirmAction: vi.fn() }))

const originalAdapter = apiClient.defaults.adapter
let calls: Array<{ url: string, method: string | undefined, body: unknown }>
let candidateRequests: string[]

function signInAs(id: number, username: string, token: string) {
  const auth = useAuthStore(pinia)
  auth.token = token
  auth.roleCode = 'ADMIN'
  auth.account = { id, username, role_code: 'ADMIN' } as NonNullable<typeof auth.account>
  auth.scopeAuthorizations = [{
    id, account_id: id, region_id: 1, scope_type: 'MANAGE', is_active: true,
    valid_from: '2020-01-01T00:00:00Z', valid_to: null,
    granted_by_account_id: null, remark: null, created_at: '2020-01-01T00:00:00Z',
  }]
  auth.meLoaded = true
}

enableAutoUnmount(afterEach)
beforeEach(() => {
  vi.stubGlobal('crypto', webcrypto)
  vi.clearAllMocks()
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
  calls = []
  candidateRequests = []
  useAuthStore(pinia).clearSession()
  signInAs(1, 'admin', 'token')
  useMetadataStore(pinia).regions = []
  apiClient.defaults.adapter = async config => {
    const url = config.url ?? ''
    const body = typeof config.data === 'string' ? JSON.parse(config.data) : config.data
    calls.push({ url, method: config.method, body })
    const ticket = { id: 5, ticket_no: 'T-5', title: '路灯损坏', status: 'PENDING_DISPATCH', priority: 'P2', fault_type: 'LAMP_OUT', region_id: 1, region_name: '东区', lighting_point_id: 2, evidences: [], rework_orders: [], repair_processes: [], dispatches: [], acceptances: [], timeline: [], created_at: '2026-01-01T00:00:00Z' }
    let data: unknown = ticket
    if (url === '/regions') data = [{ id: 1, name: '东区', is_active: true }]
    if (url === '/tickets') {
      const items = config.params.status === 'PENDING_DISPATCH' ? [ticket] : []
      data = { items, total: items.length, page: 1, page_size: 100 }
    }
    if (url === '/tickets/5/dispatch-candidates' && config.method === 'get') {
      candidateRequests.push(String(config.headers.get('Authorization')))
      const candidate = candidateRequests.length === 1
        ? { account_id: 7, username: 'old', full_name: '旧维修员', scope_authorization_id: 11 }
        : { account_id: 8, username: 'new', full_name: '新维修员', scope_authorization_id: 12 }
      data = { candidates: [{ ...candidate, active_dispatch_count: 0, max_active_dispatch: 5, recommend_score: 0.9 }], excluded: [] }
    }
    if (url === '/tickets/5/operation-fence' && config.method === 'get') data = { version: 1, epoch: '11111111-1111-4111-8111-111111111111', generation: '7' }
    if (url === '/tickets/5/dispatch' && config.method === 'post') data = { id: 12, ticket_id: 5, ticket_status: 'DISPATCHED' }
    return { data, status: url === '/tickets/5/dispatch' && config.method === 'post' ? 201 : 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
})
afterEach(() => {
  useAuthStore(pinia).clearSession()
  apiClient.defaults.adapter = originalAdapter
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  useErrorBannerStore(pinia).clear()
})

describe('dispatch session regression', () => {
  it('does not submit the old candidate when confirmation succeeds after a session change', async () => {
    let resolveConfirmation!: (confirmed: boolean) => void
    let confirmationSettled = false
    const confirmation = new Promise<boolean>(resolve => { resolveConfirmation = resolve })
    void confirmation.then(() => { confirmationSettled = true })
    vi.mocked(confirmAction).mockReturnValueOnce(confirmation)
    const dispatch = vi.spyOn(useTicketsStore(pinia), 'dispatch')
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/dispatch', component: DispatchBoardView },
      { path: '/tickets/:ticketId', component: { template: '<div />' } },
    ] })
    await router.push('/dispatch')
    await router.isReady()
    const wrapper = mount(DispatchBoardView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    expect(wrapper.get('[data-testid="dispatch-queue-row-T-5"]').attributes('aria-pressed')).toBe('true')
    expect(calls.some(call => call.url === '/tickets/5' && call.method === 'get')).toBe(true)
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    expect(candidateRequests).toEqual(['Bearer token'])
    expect(wrapper.get('[data-testid="dispatch-assignee-select"]').text()).toContain('旧维修员')
    expect(wrapper.get('[data-testid="dispatch-confirm-btn"]').attributes('disabled')).toBeUndefined()
    await wrapper.get('[data-testid="dispatch-confirm-btn"]').trigger('click')
    expect(confirmAction).toHaveBeenCalledOnce()
    expect(vi.mocked(confirmAction).mock.calls[0][0]).toMatchObject({ title: '确认派工', content: expect.stringContaining('旧维修员 (old)') })

    const auth = useAuthStore(pinia)
    const generation = auth.sessionGeneration
    expect(confirmationSettled).toBe(false)
    auth.clearSession()
    expect(auth.sessionGeneration).toBe(generation + 1)
    signInAs(2, 'new-admin', 'new-token')
    expect(auth.account?.id).toBe(2)
    await wrapper.findAll('button').find(button => button.text() === '刷新队列')!.trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="dispatch-queue-row-T-5"]').attributes('aria-pressed')).toBe('true')
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    expect(candidateRequests).toEqual(['Bearer token', 'Bearer new-token'])
    expect(wrapper.get('[data-testid="dispatch-assignee-select"]').text()).toContain('新维修员')
    expect(wrapper.get('[data-testid="dispatch-confirm-btn"]').attributes('disabled')).toBeUndefined()

    const currentRemark = wrapper.get<HTMLInputElement>('input[placeholder="派工要求或现场提示"]')
    await currentRemark.setValue('新会话派工备注')
    resolveConfirmation(true)
    await flushPromises()
    expect(confirmationSettled).toBe(true)
    expect(dispatch).not.toHaveBeenCalled()
    expect(calls.filter(call => call.method === 'post' && call.url === '/tickets/5/dispatch')).toEqual([])
    expect(calls.filter(call => call.method === 'post' && (call.url.endsWith('/dispatch') || call.url.endsWith('/reassign')))).toEqual([])
    expect(wrapper.get('[data-testid="dispatch-assignee-select"]').text()).toContain('新维修员')
    expect(currentRemark.element.value).toBe('新会话派工备注')
    wrapper.unmount()
  })

  it('posts the selected candidate when confirmation succeeds in the same session', async () => {
    let resolveConfirmation!: (confirmed: boolean) => void
    const confirmation = new Promise<boolean>(resolve => { resolveConfirmation = resolve })
    vi.mocked(confirmAction).mockReturnValueOnce(confirmation)
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/dispatch', component: DispatchBoardView },
      { path: '/tickets/:ticketId', component: { template: '<div />' } },
    ] })
    await router.push('/dispatch')
    await router.isReady()
    const wrapper = mount(DispatchBoardView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="dispatch-assignee-select"]').text()).toContain('旧维修员')
    await wrapper.get<HTMLInputElement>('input[placeholder="派工要求或现场提示"]').setValue('  现场维修要求  ')
    await wrapper.get('[data-testid="dispatch-confirm-btn"]').trigger('click')
    expect(confirmAction).toHaveBeenCalledOnce()
    expect(calls.filter(call => call.method === 'post' && call.url === '/tickets/5/dispatch')).toEqual([])
    resolveConfirmation(true)
    await vi.waitFor(() => expect(calls.filter(call => call.method === 'post' && call.url === '/tickets/5/dispatch')).toEqual([
      { url: '/tickets/5/dispatch', method: 'post', body: { technician_account_id: 7, scope_authorization_id: 11, dispatch_mode: 'AUTO_RECOMMENDED', remark: '现场维修要求' } },
    ]))
    await flushPromises()
    wrapper.unmount()
  })
})
