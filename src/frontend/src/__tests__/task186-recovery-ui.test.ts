import { webcrypto } from 'node:crypto'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ArcoVue from '@arco-design/web-vue'
import { AxiosError, AxiosHeaders } from 'axios'
import { RouterView, createMemoryHistory, createRouter } from 'vue-router'
import DispatchBoardView from '@/views/dispatch/DispatchBoardView.vue'
import TicketDetailView from '@/views/tickets/TicketDetailView.vue'
import { apiClient } from '@/shared/api'
import { setConfirmContext } from '@/shared/confirm'
import type { AuthMeOut, DispatchRecordOut, TicketStatus } from '@/shared/types'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useMetadataStore } from '@/stores/metadata'
import { pinia } from '@/stores/pinia'
import { useTicketsStore } from '@/stores/tickets'

const originalAdapter = apiClient.defaults.adapter
const payload = { technician_account_id: 7, scope_authorization_id: 11, dispatch_mode: 'AUTO_RECOMMENDED', remark: '原始现场提示' }
type Attempt = { url: string; key: string; body: unknown }
let attempts: Attempt[]
let writes: number
let detailReads: number
let failRetry: boolean
let commitBeforeLoss: boolean
let hasManage: boolean
let operationId: string
let recoveryRequests: string[]

const epoch = '11111111-1111-4111-8111-111111111111'
const recoveryIdentity = { version: 1, epoch, kind: 'dispatch', base_generation: '7' }
const createdAt = '2025-01-01T00:00:00Z'
const me: AuthMeOut = {
  account: {
    id: 1, username: 'admin', full_name: '派工管理员', employee_no: null, phone: null, email: null,
    status: 'ACTIVE', role_code: 'ADMIN', skills: [], max_active_dispatch: 0, token_version: 0,
    manager_account_id: null, last_login_at: null, created_at: createdAt,
  },
  role_code: 'ADMIN',
  scope_authorizations: [{
    id: 10, account_id: 1, region_id: 1, scope_type: 'MANAGE', is_active: true,
    valid_from: createdAt, valid_to: null, granted_by_account_id: null, remark: null, created_at: createdAt,
  }],
}
const activeDispatch: DispatchRecordOut = {
  id: 12, ticket_id: 5, region_id: 1, rework_order_id: null, technician_account_id: 7,
  scope_authorization_id: 11, dispatched_by_account_id: 1, dispatch_mode: 'AUTO_RECOMMENDED',
  status: 'PENDING_ACCEPT', recommend_score: 0.9, dispatched_at: createdAt,
  accept_deadline_at: '2026-01-01T01:00:00Z', accepted_at: null, rejected_at: null, reject_reason: null,
  completed_at: null, escalated_at: null, escalate_reason: null, cancelled_at: null, created_at: createdAt,
}

function ticket(id: number, status: TicketStatus = 'PENDING_DISPATCH') {
  return { id, ticket_no: `T-${id}`, title: `路灯故障 ${id}`, status, priority: 'P2', fault_type: 'LAMP_OUT', region_id: 1, region_name: '东区', lighting_point_id: 2, evidences: [], rework_orders: [], repair_processes: [], dispatches: status === 'DISPATCHED' ? [activeDispatch] : [], acceptances: [], timeline: [], created_at: createdAt }
}

enableAutoUnmount(afterEach)
beforeEach(() => {
  vi.stubGlobal('crypto', webcrypto)
  attempts = []
  writes = 0
  detailReads = 0
  failRetry = false
  commitBeforeLoss = true
  hasManage = true
  operationId = ''
  recoveryRequests = []
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
  const auth = useAuthStore(pinia)
  auth.clearSession()
  auth.token = 'token'
  useMetadataStore(pinia).regions = []
  apiClient.defaults.adapter = async config => {
    const url = config.url ?? ''
    let data: unknown
    if (url === '/auth/me' && config.method === 'get') {
      expect(config.headers.get('Authorization')).toBe('Bearer token')
      data = { ...me, scope_authorizations: hasManage ? me.scope_authorizations : [] }
    } else if (url === '/tickets/5/dispatch' && config.method === 'post') {
      const attempt = { url, key: String(config.headers.get('Idempotency-Key')), body: JSON.parse(String(config.data)) }
      attempts.push(attempt)
      if (attempts.length === 1) {
        operationId = String(config.headers.get('X-Operation-Id'))
        if (commitBeforeLoss) writes++
        throw new AxiosError('Dispatch response lost', 'ERR_NETWORK', config)
      }
      if (failRetry) throw new AxiosError('Response lost again', 'ERR_NETWORK', config)
      if (attempt.key !== attempts[0].key || JSON.stringify(attempt.body) !== JSON.stringify(attempts[0].body)) throw new Error('Not an idempotent replay')
      data = { id: 12, ticket_id: 5, ticket_status: 'DISPATCHED', ticket_priority: 'P2' }
    } else if (url === '/tickets') {
      const items = config.params.status === 'PENDING_DISPATCH' ? [ticket(5), ticket(6)] : []
      data = { items, total: items.length, page: 1, page_size: 100 }
    } else if (url === '/tickets/5') {
      detailReads++
      data = ticket(5, writes ? 'DISPATCHED' : 'PENDING_DISPATCH')
    } else if (url === '/tickets/6') data = ticket(6)
    else if (url === '/regions') data = [{ id: 1, name: '东区', is_active: true }]
    else if (url.endsWith('/dispatch-candidates')) data = { candidates: [{ account_id: 7, username: 'tech', full_name: '维修员', scope_authorization_id: 11, active_dispatch_count: 0, max_active_dispatch: 5, recommend_score: 0.9 }], excluded: [] }
    else if (url === '/tickets/5/operation-fence' && config.method === 'get') data = { version: 1, epoch, generation: '7' }
    else if ((!commitBeforeLoss && !hasManage) && url.startsWith(`/tickets/5/operations/${operationId}`)) {
      const operationPath = `/tickets/5/operations/${operationId}`
      recoveryRequests.push(`${config.method} ${url}`)
      expect(config.headers.get('Authorization')).toBe('Bearer token')
      for (const header of ['Idempotency-Key', 'X-Operation-Version', 'X-Operation-Epoch', 'X-Operation-Id', 'X-Operation-Generation']) {
        expect(config.headers.has(header)).toBe(false)
      }
      if (url === operationPath && config.method === 'get') {
        expect(config.params).toEqual(recoveryIdentity)
        expect(config.data).toBeUndefined()
        data = { status: 'UNKNOWN' }
      } else if (url === `${operationPath}/abandon` && config.method === 'post') {
        expect(config.params).toBeUndefined()
        expect(JSON.parse(String(config.data))).toEqual(recoveryIdentity)
        data = { status: 'ABANDONED_SAFE' }
      } else throw new Error(`Unexpected recovery request: ${config.method} ${url}`)
    } else if (url === '/health') data = { upload_limits: { max_file_bytes: 1000, max_files: 10, ai_request_timeout_ms: 1000 } }
    else throw new Error(`Unexpected request: ${config.method} ${url}`)
    const replay = url === '/tickets/5/dispatch' && config.method === 'post'
    return { config, data, status: replay ? 201 : 200, statusText: replay ? 'Created' : 'OK', headers: new AxiosHeaders(replay ? { 'x-idempotent-replay': 'true' } : {}) }
  }
})
afterEach(() => {
  useAuthStore(pinia).clearSession()
  sessionStorage.removeItem('tomori:ticket-operations:v1:1')
  useErrorBannerStore(pinia).clear()
  apiClient.defaults.adapter = originalAdapter
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

async function startLostDispatch() {
  await useAuthStore(pinia).loadMe()
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/dispatch', component: DispatchBoardView },
    { path: '/tickets/:ticketId', component: TicketDetailView },
  ] })
  await router.push('/dispatch')
  await router.isReady()
  const wrapper = mount(RouterView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
  setConfirmContext(wrapper.vm.$.appContext)
  await flushPromises()
  await wrapper.get('[data-testid="dispatch-queue-row-T-5"]').trigger('click')
  await flushPromises()
  await wrapper.get('[data-testid="dispatch-open-btn"]').trigger('click')
  await flushPromises()
  await wrapper.get('input[placeholder="派工要求或现场提示"]').setValue(payload.remark)
  await wrapper.get('[data-testid="dispatch-confirm-btn"]').trigger('click')
  await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="确认派工"]')?.contains(document.activeElement)).toBe(true))
  const dialog = document.querySelector('[role="dialog"][aria-label="确认派工"]')!
  const confirm = Array.from(dialog.querySelectorAll('button')).find(button => button.textContent?.trim() === '确认')!
  confirm.click()
  await vi.waitFor(() => expect(useTicketsStore(pinia).ticketIntents[5]?.phase).toBe('unknown'))
  await flushPromises()
  expect(attempts).toHaveLength(1)
  expect(attempts[0].body).toEqual(payload)
  expect(attempts[0].key).toBeTruthy()
  expect(writes).toBe(commitBeforeLoss ? 1 : 0)
  await wrapper.findAll('a').find(link => link.text() === '工单详情')!.trigger('click')
  await vi.waitFor(() => expect(router.currentRoute.value.path).toBe('/tickets/5'))
  await flushPromises()
  return { wrapper, router }
}

function button(wrapper: ReturnType<typeof mount>, text: string) {
  const found = wrapper.findAll('button').find(item => item.text() === text)
  expect(found).toBeDefined()
  return found!
}

describe('dispatch recovery through real routes', () => {
  it('preserves the original request through navigation and a detail refresh in the same session, then replays it once', async () => {
    const { wrapper, router } = await startLostDispatch()
    expect(wrapper.text()).toContain('派工」结果未知')
    expect(useTicketsStore(pinia).ticketIntents[5]).toMatchObject({ kind: 'dispatch', phase: 'unknown', key: attempts[0].key, payload })
    expect(wrapper.find('[data-testid="escalation-reassign-btn"]').attributes('disabled')).toBeDefined()
    expect(wrapper.findAll('button').some(item => item.text() === '立即派工')).toBe(false)
    await wrapper.get('[data-testid="escalation-reassign-btn"]').trigger('click')
    expect(wrapper.find('[role="dialog"][aria-label="改派 / 超时升级改派"]').isVisible()).toBe(false)
    expect(attempts).toHaveLength(1)
    const beforeRefresh = detailReads
    await button(wrapper, '刷新详情').trigger('click')
    await vi.waitFor(() => expect(detailReads).toBeGreaterThan(beforeRefresh))
    await flushPromises()
    expect(wrapper.text()).toContain('派工」结果未知')
    expect(attempts).toHaveLength(1)

    await router.push('/tickets/6')
    await flushPromises()
    expect(wrapper.text()).not.toContain('派工」结果未知')
    expect(button(wrapper, '立即派工').attributes('disabled')).toBeUndefined()
    await button(wrapper, '立即派工').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="dialog"][aria-label="指派区域授权维修员"]').isVisible()).toBe(true)
    expect(attempts).toHaveLength(1)
    await router.push('/tickets/5')
    await flushPromises()
    expect(wrapper.text()).toContain('派工」结果未知')

    const readsBeforeReplay = detailReads
    await button(wrapper, '原样重试').trigger('click')
    await vi.waitFor(() => expect(useTicketsStore(pinia).ticketIntents[5]).toBeUndefined())
    await flushPromises()
    expect(attempts).toEqual([attempts[0], attempts[0]])
    expect(writes).toBe(1)
    expect(detailReads).toBeGreaterThan(readsBeforeReplay)
    expect(wrapper.text()).toContain('原操作已确认完成')
    expect(wrapper.text()).not.toContain('派工」结果未知')
  })

  it('retains the original request after a failed retry', async () => {
    const { wrapper } = await startLostDispatch()
    failRetry = true
    await button(wrapper, '原样重试').trigger('click')
    await vi.waitFor(() => expect(attempts).toHaveLength(2))
    await vi.waitFor(() => expect(useTicketsStore(pinia).ticketIntents[5]?.phase).toBe('unknown'))
    expect(attempts[1]).toEqual(attempts[0])
    expect(useTicketsStore(pinia).ticketIntents[5]).toMatchObject({ kind: 'dispatch', phase: 'unknown', key: attempts[0].key, payload })
    expect(wrapper.text()).toContain('派工」结果未知')
    expect(writes).toBe(1)
  })

  it('queries and safely abandons a pending dispatch after the same owner loses MANAGE', async () => {
    commitBeforeLoss = false
    const { wrapper } = await startLostDispatch()
    hasManage = false
    const auth = useAuthStore(pinia)
    await auth.loadMe()
    expect(auth.scopeAuthorizations).toEqual([])

    await wrapper.get('[data-testid="ticket-operation-query"]').trigger('click')
    await vi.waitFor(() => expect(wrapper.get('[data-testid="ticket-operation-pending"]').text()).toContain('未确定'))
    const operationPath = `/tickets/5/operations/${operationId}`
    expect(recoveryRequests).toEqual([`get ${operationPath}`])
    expect(attempts).toHaveLength(1)

    await wrapper.get('[data-testid="ticket-operation-abandon"]').trigger('click')
    const title = '弃用工单 #5 的操作？'
    const dialogSelector = `[role="dialog"][aria-label="${title}"]`
    await vi.waitFor(() => expect(document.querySelector(dialogSelector)?.contains(document.activeElement)).toBe(true))
    const dialog = document.querySelector(dialogSelector)!
    expect(dialog.textContent).toContain('其他标签页')
    const confirm = Array.from(dialog.querySelectorAll('button')).find(item => item.textContent?.trim() === '确认弃用')!
    confirm.click()
    await vi.waitFor(() => expect(wrapper.get('[data-testid="ticket-operation-notice"]').text()).toContain('已安全弃用'))
    await flushPromises()
    expect(recoveryRequests).toEqual([`get ${operationPath}`, `post ${operationPath}/abandon`])
    expect(attempts).toHaveLength(1)
    expect(writes).toBe(0)
    expect(sessionStorage.getItem('tomori:ticket-operations:v1:1')).toBeNull()
    expect(wrapper.findAll('button').some(item => item.text() === '立即派工')).toBe(false)
  })

  it('shows the immutable original payload after returning to the ticket', async () => {
    const { wrapper } = await startLostDispatch()
    expect(wrapper.text()).toContain('派工」结果未知')
    const summary = wrapper.get('[data-testid="ticket-intent-summary"]')
    expect(summary.text()).toContain('原始现场提示')
    expect(summary.text()).toContain('7')
    expect(summary.text()).toContain('11')
    expect(summary.text()).toContain('AUTO_RECOMMENDED')
    expect(summary.find('input, textarea, select, button').exists()).toBe(false)
  })
})
