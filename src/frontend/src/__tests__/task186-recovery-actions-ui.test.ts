import { webcrypto } from 'node:crypto'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ArcoVue from '@arco-design/web-vue'
import { AxiosError, AxiosHeaders } from 'axios'
import { RouterView, createMemoryHistory, createRouter } from 'vue-router'
import TicketDetailView from '@/views/tickets/TicketDetailView.vue'
import { apiClient } from '@/shared/api'
import { setConfirmContext } from '@/shared/confirm'
import type { AuthMeOut } from '@/shared/types'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { pinia } from '@/stores/pinia'
import { useTicketsStore } from '@/stores/tickets'

const originalAdapter = apiClient.defaults.adapter
type Kind = 'regrade' | 'acceptance' | 'reviewResolve' | 'cancel'
type Attempt = { url: string; key: string; body: unknown }
let attempts: Attempt[]
let writes: number
let detailReads: number
let status: string
let priority: 'P1' | 'P2'
let priorityChanges: number
let rejectNextRetry: boolean
let kind: Kind

function ticket() {
  return { id: 5, ticket_no: 'T-5', title: '路灯损坏', description: '现场', status, priority, fault_type: 'LAMP_OUT', reporter_account_id: 1, lighting_point_id: 2, region_id: 1, rework_count: 0, is_sla_overdue: false, evidences: [], rework_orders: [], repair_processes: [], dispatches: [], acceptances: [], timeline: [], created_at: '2026-01-01T00:00:00Z' }
}

enableAutoUnmount(afterEach)
beforeEach(() => {
  vi.stubGlobal('crypto', webcrypto)
  attempts = []
  writes = 0
  detailReads = 0
  priority = 'P2'
  priorityChanges = 0
  rejectNextRetry = false
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
  const auth = useAuthStore(pinia)
  auth.clearSession()
  auth.token = 'token'
  apiClient.defaults.adapter = async config => {
    const url = config.url ?? ''
    let data: unknown
    const headers = new AxiosHeaders()
    if (url === '/auth/me' && config.method === 'get') {
      expect(config.headers.get('Authorization')).toBe('Bearer token')
      const role = kind === 'acceptance' ? 'INSPECTOR' : 'ADMIN'
      const createdAt = '2025-01-01T00:00:00Z'
      data = {
        account: {
          id: 1, username: 'operator', full_name: '工单操作员', employee_no: null, phone: null, email: null,
          status: 'ACTIVE', role_code: role, skills: [], max_active_dispatch: 0, token_version: 0,
          manager_account_id: null, last_login_at: null, created_at: createdAt,
        },
        role_code: role,
        scope_authorizations: role === 'INSPECTOR' ? [{
          id: 4, account_id: 1, region_id: 1, scope_type: 'INSPECT', is_active: true,
          valid_from: createdAt, valid_to: null, granted_by_account_id: null, remark: null, created_at: createdAt,
        }] : [],
      } satisfies AuthMeOut
    } else if (url === '/health') data = { upload_limits: { max_file_bytes: 1000000, max_files: 10, ai_request_timeout_ms: 1000 } }
    else if (url === '/tickets/5/operation-fence' && config.method === 'get') data = { version: 1, epoch: '11111111-1111-4111-8111-111111111111', generation: '7' }
    else if (url === '/tickets/5' && config.method === 'get') { detailReads++; data = ticket() }
    else if (url === '/tickets/5/evidences' && config.method === 'post') data = [{ id: 41, evidence_type: 'ACCEPTANCE_PHOTO' }]
    else if (config.method === 'post' && url === `/tickets/5/${kind === 'reviewResolve' ? 'review-resolve' : kind}`) {
      const attempt = { url, key: String(config.headers.get('Idempotency-Key')), body: JSON.parse(String(config.data)) }
      attempts.push(attempt)
      if (attempts.length === 1) {
        writes++
        if (kind === 'regrade') {
          expect(attempt.body).toMatchObject({ priority: 'P1' })
          priority = 'P1'
          priorityChanges++
        }
        if (kind === 'acceptance') status = 'CLOSED'
        if (kind === 'reviewResolve') status = 'PENDING_DISPATCH'
        if (kind === 'cancel') status = 'CANCELLED'
        throw new AxiosError('Response lost after commit', 'ERR_NETWORK', config)
      }
      if (attempt.key !== attempts[0].key || JSON.stringify(attempt.body) !== JSON.stringify(attempts[0].body)) throw new Error('Not an idempotent replay')
      if (rejectNextRetry) {
        rejectNextRetry = false
        throw new AxiosError('Rejected', undefined, config, undefined, {
          config, status: 422, statusText: 'Rejected', headers: new AxiosHeaders({ 'x-request-id': 'req-1' }),
          data: { error: { code: 'INVALID_STATE_TRANSITION', message: 'Rejected', message_key: 'error.invalid_state_transition', timestamp: '2026-01-01T00:00:00Z', details: null, request_id: 'req-1' } },
        })
      }
      headers.set('x-idempotent-replay', 'true')
      data = kind === 'acceptance' ? { decision: 'APPROVED', ticket: ticket(), rework_order: null } : ticket()
    } else throw new Error(`Unexpected request: ${config.method} ${url}`)
    return { config, data, status: 200, statusText: 'OK', headers }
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

function button(wrapper: ReturnType<typeof mount>, text: string) {
  const found = wrapper.findAll('button').find(item => item.text() === text)
  expect(found).toBeDefined()
  return found!
}

async function confirm(title: string, text: string) {
  const findDialog = () => document.querySelector(`[role="dialog"][aria-label="${title}"]`)
  await vi.waitFor(() => expect(findDialog()?.contains(document.activeElement)).toBe(true))
  const dialog = findDialog()!
  const target = Array.from(dialog.querySelectorAll('button')).find(item => item.textContent?.trim() === text)
  expect(target).toBeDefined()
  target!.click()
  await vi.waitFor(() => expect(dialog.isConnected).toBe(false))
  await flushPromises()
}

async function openTicket(action: Kind) {
  kind = action
  status = action === 'acceptance' ? 'PENDING_ACCEPTANCE' : action === 'reviewResolve' ? 'MANUAL_REVIEW' : 'PENDING_DISPATCH'
  await useAuthStore(pinia).loadMe()
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/tickets/:ticketId', component: TicketDetailView },
    { path: '/away', component: { template: '<div>离开工单</div>' } },
  ] })
  await router.push('/tickets/5')
  await router.isReady()
  const wrapper = mount(RouterView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
  setConfirmContext(wrapper.vm.$.appContext)
  await flushPromises()
  return { wrapper, router }
}

async function submit(wrapper: ReturnType<typeof mount>, action: Kind) {
  if (action === 'regrade') {
    await button(wrapper, '手工调级').trigger('click')
    const label = wrapper.findAll('label').find(item => item.text().startsWith('目标优先级'))!
    await label.get('.arco-select').trigger('click')
    await flushPromises()
    const option = Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option')).find(item => item.textContent?.includes('P1 特急') && !item.closest('[style*="display: none"]'))
    expect(option).toBeDefined()
    option!.click()
    await flushPromises()
    await wrapper.get('textarea[placeholder="请填写优先级调整理由"]').setValue('原调级原因')
    await button(wrapper, '确认调级').trigger('click')
  } else if (action === 'acceptance') {
    const input = wrapper.get('#accept-photo-file-input')
    const photo = new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'accept.png', { type: 'image/png' })
    Object.defineProperty(input.element, 'files', { configurable: true, value: [photo] })
    await input.trigger('change')
    await flushPromises()
    expect(wrapper.text()).toContain('accept.png')
    await wrapper.get('[data-testid="accept-pass-btn"]').trigger('click')
    await wrapper.get('[data-testid="accept-comment-input"]').setValue('验收通过')
    await wrapper.get('[data-testid="accept-submit-btn"]').trigger('click')
    await confirm('确认验收通过', '确认通过')
  } else if (action === 'reviewResolve') {
    await wrapper.get('input[value="APPROVE_REASSIGN"]').setValue(true)
    await wrapper.get('[data-testid="escalation-resolve-reason-input"]').setValue('原复核原因')
    await wrapper.get('[data-testid="escalation-resolve-btn"]').trigger('click')
    await confirm('确认复核裁决', '确认裁决')
  } else {
    await wrapper.get('[data-testid="workorder-cancel-reason-input"]').setValue('原撤销原因')
    await wrapper.get('[data-testid="workorder-cancel-confirm-btn"]').trigger('click')
    await confirm('确认撤销误报', '确认撤销')
  }
  await vi.waitFor(() => expect(useTicketsStore(pinia).ticketIntents[5]?.phase).toBe('unknown'))
  await flushPromises()
}

describe('ticket action recovery through real routes', () => {
  it.each([
    ['regrade', { priority: 'P1', reason: '原调级原因' }],
    ['acceptance', { decision: 'APPROVED', comment: '验收通过', evidence_ids: [41] }],
    ['reviewResolve', { resolution: 'APPROVE_REASSIGN', reason: '原复核原因' }],
    ['cancel', { cancel_reason: '原撤销原因' }],
  ] as const)('replays %s after returning to the ticket in the same session', async (action, body) => {
    const { wrapper, router } = await openTicket(action)
    if (action === 'regrade') expect(priority).toBe('P2')
    await submit(wrapper, action)
    if (action === 'regrade') { expect(priority).toBe('P1'); expect(priorityChanges).toBe(1) }
    expect(attempts).toHaveLength(1)
    expect(attempts[0].key).toBeTruthy()
    expect(attempts[0].body).toEqual(body)
    expect(writes).toBe(1)
    const original = attempts[0]
    expect(useTicketsStore(pinia).ticketIntents[5]).toMatchObject({ kind: action, phase: 'unknown', key: original.key })

    await router.push('/away')
    await flushPromises()
    expect(wrapper.text()).toContain('离开工单')
    await router.push('/tickets/5')
    await flushPromises()
    expect(wrapper.text()).toContain('结果未知')
    expect(wrapper.get('[data-testid="ticket-intent-summary"]').find('input, textarea, select, button').exists()).toBe(false)
    const beforeRefresh = detailReads
    await button(wrapper, '刷新详情').trigger('click')
    await vi.waitFor(() => expect(detailReads).toBeGreaterThan(beforeRefresh))
    await flushPromises()
    expect(useTicketsStore(pinia).ticketIntents[5]).toMatchObject({ kind: action, phase: 'unknown', key: original.key })
    expect(wrapper.text()).toContain('结果未知')
    expect(attempts).toHaveLength(1)

    await button(wrapper, '原样重试').trigger('click')
    await vi.waitFor(() => expect(useTicketsStore(pinia).ticketIntents[5]).toBeUndefined())
    await flushPromises()
    expect(attempts).toEqual([original, original])
    expect(writes).toBe(1)
    if (action === 'regrade') { expect(priority).toBe('P1'); expect(priorityChanges).toBe(1); expect(useTicketsStore(pinia).detail?.priority).toBe('P1') }
    expect(wrapper.text()).not.toContain('结果未知')
    if (action === 'acceptance') expect(useTicketsStore(pinia).getUploadedEvidence(5, 'acceptance')).toEqual([])
  })

  it('keeps the original regrade intent after a trusted 422 and later replays it', async () => {
    const { wrapper, router } = await openTicket('regrade')
    expect(priority).toBe('P2')
    await submit(wrapper, 'regrade')
    const original = attempts[0]
    expect(original.body).toEqual({ priority: 'P1', reason: '原调级原因' })
    expect(priority).toBe('P1')
    expect(priorityChanges).toBe(1)
    await router.push('/away')
    await flushPromises()
    await router.push('/tickets/5')
    await flushPromises()
    rejectNextRetry = true
    await button(wrapper, '原样重试').trigger('click')
    await vi.waitFor(() => expect(attempts).toHaveLength(2))
    await vi.waitFor(() => expect(useTicketsStore(pinia).ticketIntents[5]?.phase).toBe('unknown'))
    await flushPromises()
    expect(attempts).toEqual([original, original])
    expect(useTicketsStore(pinia).ticketIntents[5]).toMatchObject({ kind: 'regrade', phase: 'unknown', key: original.key, payload: original.body })
    expect(wrapper.text()).toContain('结果未知')
    expect(wrapper.text()).not.toContain('原操作已确认完成')
    expect(priority).toBe('P1')
    expect(priorityChanges).toBe(1)
    expect(writes).toBe(1)
    await button(wrapper, '原样重试').trigger('click')
    await vi.waitFor(() => expect(useTicketsStore(pinia).ticketIntents[5]).toBeUndefined())
    await flushPromises()
    expect(attempts).toEqual([original, original, original])
    expect(priority).toBe('P1')
    expect(priorityChanges).toBe(1)
    expect(writes).toBe(1)
    expect(wrapper.text()).toContain('原操作已确认完成')
  })
})
