/// <reference types="node" />
import { webcrypto } from 'node:crypto'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ArcoVue, { Select } from '@arco-design/web-vue'
import { AxiosError, AxiosHeaders, type InternalAxiosRequestConfig } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import { dispatchTicketApi, type DispatchTicketPayload } from '@/api/dispatches'
import TicketDetailView from '@/views/tickets/TicketDetailView.vue'
import { apiClient } from '@/shared/api'
import { isValidIdempotencyKey, useIdempotentSubmit } from '@/shared/idempotency'
import type { AuthMeOut, DispatchMode, DispatchRecordOut, TicketStatus } from '@/shared/types'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { pinia } from '@/stores/pinia'
import { useTicketsStore } from '@/stores/tickets'

type Payload = Record<string, unknown>
type Attempt = { key: string; payload: Payload; replay: boolean }
const originalAdapter = apiClient.defaults.adapter
const fence = { version: 1, epoch: '3e3520dc-50a8-4736-a6c6-0f987e283865', generation: '1' }
const createdAt = '2026-01-01T00:00:00Z'
const adminMe: AuthMeOut = {
  account: {
    id: 1, username: 'admin', full_name: '区域管理员', role_code: 'ADMIN', status: 'ACTIVE', employee_no: null,
    phone: null, email: null, skills: [], max_active_dispatch: 5, token_version: 0, manager_account_id: null,
    last_login_at: null, created_at: createdAt,
  },
  role_code: 'ADMIN',
  scope_authorizations: [{
    id: 1, account_id: 1, region_id: 1, scope_type: 'MANAGE', is_active: true,
    valid_from: '2000-01-01T00:00:00Z', valid_to: null, granted_by_account_id: null, remark: null, created_at: createdAt,
  }],
}
let attempts: Attempt[]
let writes: Array<{ id: number; payload: Payload }>
let dispatches: DispatchRecordOut[]
let status: TicketStatus
let failFirst: 'after-write' | 'before-write' | 'rejected' | null
let endpoint: 'dispatch' | 'reassign'
let detailReads: number
let failRefresh: boolean
let overdueStage: 'RESPONSE' | 'REPAIR' | null

function response(config: InternalAxiosRequestConfig, data: unknown, status = 200, replay = false) {
  return { config, data, status, statusText: status === 201 ? 'Created' : 'OK', headers: new AxiosHeaders(replay ? { 'x-idempotent-replay': 'true' } : {}) }
}

function dispatchRecord(id: number, ticketId: number, technicianId: number, scopeId: number, mode: DispatchMode): DispatchRecordOut {
  return {
    id, ticket_id: ticketId, ticket_status: 'DISPATCHED', region_id: 1, rework_order_id: null,
    technician_account_id: technicianId, scope_authorization_id: scopeId, dispatched_by_account_id: adminMe.account.id,
    dispatch_mode: mode, status: 'PENDING_ACCEPT', recommend_score: null, dispatched_at: createdAt,
    accept_deadline_at: '2026-01-01T02:00:00Z', accepted_at: null, rejected_at: null, reject_reason: null,
    completed_at: null, escalated_at: null, escalate_reason: null, cancelled_at: null, created_at: createdAt,
  }
}

function existingDispatch(ticketId: number) {
  return dispatchRecord(90 + ticketId, ticketId, 9, 13, 'MANUAL')
}

function ticketDetail(id: number, ticketStatus: TicketStatus, records: DispatchRecordOut[]) {
  return {
    id, ticket_no: `T-${id}`, title: id === 5 ? '路灯损坏' : `工单 ${id}`, description: '', status: ticketStatus,
    priority: 'P2', fault_type: 'LAMP_OUT', report_source: 'MANUAL_INSPECT', reporter_account_id: 2,
    confirmed_by_inspector: true, confirmed_by_inspector_id: 2, confirmed_at: createdAt,
    lighting_point_id: 2, region_id: 1, rework_count: 0, is_sla_overdue: overdueStage !== null, overdue_stage: overdueStage,
    response_deadline_at: overdueStage ? '2000-01-01T00:00:00Z' : null,
    repair_deadline_at: overdueStage ? '2000-01-02T00:00:00Z' : null,
    evidences: [], rework_orders: [], repair_processes: [], dispatches: records, acceptances: [], timeline: [], created_at: createdAt,
  }
}

function installServiceMock() {
  const saved = new Map<string, { payload: string; result: object }>()
  apiClient.defaults.adapter = async config => {
    if (config.method === 'get' && config.url === '/auth/me') {
      expect(config.headers.get('Authorization')).toBe('Bearer test-token')
      return response(config, adminMe)
    }
    if (config.method === 'get' && config.url === '/tickets/5/operation-fence') return response(config, fence)
    if (config.method === 'get' && config.url === '/health') {
      return response(config, { upload_limits: { max_file_bytes: 15728640, max_files: 10, ai_request_timeout_ms: 690000 } })
    }
    if (config.method === 'get' && config.url === '/tickets/5') {
      detailReads++
      if (failRefresh && detailReads > 1) throw new AxiosError('Refresh failed', 'ERR_NETWORK', config)
      return response(config, ticketDetail(5, status, dispatches))
    }
    if (config.method === 'get' && config.url === '/tickets/5/dispatch-candidates') {
      return response(config, { candidates: [
        { account_id: 7, username: 'one', full_name: '维修员甲', scope_authorization_id: 11, active_dispatch_count: 0, max_active_dispatch: 5, recommend_score: 0.9 },
        { account_id: 8, username: 'two', full_name: '维修员乙', scope_authorization_id: 12, active_dispatch_count: 0, max_active_dispatch: 5, recommend_score: 0.8 },
      ], excluded: [] })
    }
    if (config.method !== 'post' || config.url !== `/tickets/5/${endpoint}`) {
      throw new Error(`Unexpected request: ${config.method} ${config.url}`)
    }
    const responseStatus = endpoint === 'dispatch' ? 201 : 200
    const key = String(config.headers.get('Idempotency-Key'))
    const payload = JSON.parse(String(config.data)) as Payload
    const previous = saved.get(key)
    attempts.push({ key, payload, replay: Boolean(previous) })
    if (previous) {
      expect(JSON.stringify(payload)).toBe(previous.payload)
      return response(config, previous.result, responseStatus, true)
    }
    const failure = failFirst
    failFirst = null
    if (failure === 'before-write') throw new AxiosError('Request never reached the service', 'ERR_NETWORK', config)
    if (failure === 'rejected') throw new AxiosError('Rejected', undefined, config, undefined, {
      config, data: { error: { code: 'DISPATCH_TECHNICIAN_NOT_ELIGIBLE', message: '维修员不可用', message_key: 'error.dispatch_technician_not_eligible', details: null, request_id: 'request-1', timestamp: '2026-01-01T00:00:00Z' } },
      status: 422, statusText: 'Unprocessable Entity', headers: new AxiosHeaders({ 'x-request-id': 'request-1' }),
    })
    if (writes.length > 0) {
      throw new AxiosError('Ticket already dispatched', undefined, config, undefined, {
        config, data: { error: { code: 'INVALID_STATE_TRANSITION', message: '工单状态已变更' } },
        status: 422, statusText: 'Unprocessable Entity', headers: new AxiosHeaders(),
      })
    }
    const id = 100 + writes.length
    writes.push({ id, payload })
    status = 'DISPATCHED'
    const result = dispatchRecord(id, 5, Number(payload.technician_account_id), Number(payload.scope_authorization_id), endpoint === 'dispatch' ? 'MANUAL' : 'REASSIGN')
    dispatches = endpoint === 'dispatch' ? [result] : [
      { ...dispatches[0], status: 'CANCELLED', cancelled_at: createdAt }, result,
    ]
    saved.set(key, { payload: JSON.stringify(payload), result })
    if (failure === 'after-write') throw new AxiosError('Response lost after commit', 'ERR_NETWORK', config)
    return response(config, result, responseStatus)
  }
}

enableAutoUnmount(afterEach)
beforeEach(async () => {
  attempts = []
  writes = []
  dispatches = []
  status = 'PENDING_DISPATCH'
  failFirst = 'after-write'
  endpoint = 'dispatch'
  detailReads = 0
  failRefresh = false
  overdueStage = null
  vi.stubGlobal('crypto', webcrypto)
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  const auth = useAuthStore(pinia)
  auth.clearSession()
  sessionStorage.removeItem('tomori:ticket-operations:v1:1')
  auth.token = 'test-token'
  useErrorBannerStore(pinia).clear()
  installServiceMock()
  await auth.loadMe()
})
afterEach(() => {
  apiClient.defaults.adapter = originalAdapter
  useAuthStore(pinia).clearSession()
  sessionStorage.removeItem('tomori:ticket-operations:v1:1')
  useErrorBannerStore(pinia).clear()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

async function openForm(action: 'dispatch' | 'reassign') {
  endpoint = action
  status = action === 'dispatch' ? 'PENDING_DISPATCH' : 'DISPATCHED'
  dispatches = action === 'dispatch' ? [] : [existingDispatch(5)]
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/tickets/:ticketId', component: TicketDetailView },
    { path: '/tickets', component: { template: '<div />' } },
  ] })
  await router.push('/tickets/5')
  await router.isReady()
  const wrapper = mount(TicketDetailView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue] } })
  await flushPromises()
  if (action === 'dispatch') await wrapper.findAll('button').find(button => button.text() === '立即派工')!.trigger('click')
  else await wrapper.get('[data-testid="escalation-reassign-btn"]').trigger('click')
  await flushPromises()
  const title = action === 'dispatch' ? '指派区域授权维修员' : '改派 / 超时升级改派'
  const dialog = wrapper.get(`[role="dialog"][aria-label="${title}"]`)
  const choose = async (name: string) => {
    await dialog.get('.arco-select').trigger('click')
    await flushPromises()
    const option = Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option')).find(item => item.textContent?.includes(name) && !item.closest('[style*="display: none"]'))
    expect(option).toBeDefined()
    option!.click()
    await flushPromises()
  }
  await choose('维修员甲')
  const text = wrapper.get(action === 'dispatch' ? 'textarea[placeholder="可填写现场注意事项"]' : 'textarea[placeholder="请填写改派或超时升级改派原因"]')
  await text.setValue('现场断电')
  const submit = wrapper.findAll('button').find(button => button.text() === (action === 'dispatch' ? '确认派工' : '确认改派'))!
  const retry = async () => {
    const button = dialog.findAll('button').find(item => item.text() === '原样重试')
    expect(button).toBeDefined()
    expect(button!.attributes('disabled')).toBeUndefined()
    await button!.trigger('click')
    await flushPromises()
  }
  const submitWithError = async (code = 'SERVICE_UNAVAILABLE') => {
    await submit.trigger('click')
    await vi.waitFor(() => expect(useErrorBannerStore(pinia).banner?.code).toBe(code))
    await flushPromises()
  }
  return { wrapper, text, submit, choose, dialog, retry, submitWithError }
}

describe('task186 idempotency after response loss', () => {
  it.each(['RESPONSE', 'REPAIR'] as const)('shows repair overdue duration only for the %s stage', async stage => {
    overdueStage = stage
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/tickets/:ticketId', component: TicketDetailView },
      { path: '/tickets', component: { template: '<div />' } },
    ] })
    await router.push('/tickets/5')
    await router.isReady()
    const wrapper = mount(TicketDetailView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    expect(wrapper.get('[data-overdue-stage]').attributes('data-overdue-stage')).toBe(stage)
    const repairDeadline = wrapper.get('[data-testid="workorder-detail-repair-deadline"]')
    expect(repairDeadline.text().includes('已超时')).toBe(stage === 'REPAIR')
    expect(repairDeadline.find('.is-overdue-text').exists()).toBe(stage === 'REPAIR')
  })

  it.each(['after-write', 'before-write'] as const)('distinguishes %s and returns the service result with its replay flag', async failure => {
    failFirst = failure
    const submitter = useIdempotentSubmit()
    const payload: DispatchTicketPayload = { technician_account_id: 7, scope_authorization_id: 11, dispatch_mode: 'MANUAL', remark: '现场断电' }
    const sessionGeneration = useAuthStore(pinia).sessionGeneration
    const send = () => submitter.run((key, replay) => dispatchTicketApi(5, payload, {
      headers: { 'Idempotency-Key': key },
      sessionGeneration,
    }, replay))
    await expect(send()).rejects.toMatchObject({ error: { code: 'SERVICE_UNAVAILABLE' } })
    const key = submitter.currentKey.value
    expect(isValidIdempotencyKey(key!)).toBe(true)
    expect(submitter.isSubmitting.value).toBe(false)
    expect(submitter.lastReplayed.value).toBe(false)
    expect(writes).toHaveLength(failure === 'after-write' ? 1 : 0)
    const result = await send()
    expect(result).toMatchObject({ id: 100, ticket_id: 5, ticket_status: 'DISPATCHED' })
    expect(attempts.map(attempt => attempt.key)).toEqual([key, key])
    expect(attempts.map(attempt => attempt.replay)).toEqual([false, failure === 'after-write'])
    expect(writes).toEqual([{ id: 100, payload }])
    expect(submitter.lastReplayed.value).toBe(failure === 'after-write')
    expect(submitter.currentKey.value).toBeNull()
    expect(submitter.ensureKey()).not.toBe(key)
  })

  it.each(['dispatch', 'reassign'] as const)('retries %s with the same key after the mock committed but lost its response', async action => {
    const { wrapper, text, submit, retry, submitWithError } = await openForm(action)
    await submitWithError()
    expect(writes).toHaveLength(1)
    expect(attempts).toHaveLength(1)
    expect(isValidIdempotencyKey(attempts[0].key)).toBe(true)
    expect(wrapper.text()).not.toContain(action === 'dispatch' ? '已派工给' : '已改派给')
    expect((text.element as HTMLTextAreaElement).value).toBe('现场断电')
    expect(submit.attributes('disabled')).toBeDefined()
    expect(detailReads).toBe(1)
    await retry()
    expect(attempts).toEqual([
      { key: attempts[0].key, payload: writes[0].payload, replay: false },
      { key: attempts[0].key, payload: writes[0].payload, replay: true },
    ])
    expect(writes).toHaveLength(1)
    expect(detailReads).toBe(2)
    expect(useTicketsStore(pinia).detail?.status).toBe('DISPATCHED')
    expect(wrapper.text()).toContain('原操作已确认完成，请核对工单详情')
    expect(useErrorBannerStore(pinia).banner).toBeNull()
  })

  it('keeps dispatch locked after a refresh observes the committed state', async () => {
    const { wrapper, text, submit, dialog, retry, submitWithError } = await openForm('dispatch')
    await submitWithError()
    expect(writes).toHaveLength(1)
    expect(text.attributes('disabled')).toBeDefined()
    expect(dialog.text()).toContain('派工结果未知')
    expect(dialog.getComponent(Select).props('disabled')).toBe(true)
    await dialog.findAll('button').find(button => button.text() === '刷新核对')!.trigger('click')
    await flushPromises()
    expect(attempts).toHaveLength(1)
    expect(useTicketsStore(pinia).detail?.status).toBe('DISPATCHED')
    expect(useTicketsStore(pinia).ticketIntents[5]).toMatchObject({ kind: 'dispatch', phase: 'unknown', key: attempts[0].key, payload: attempts[0].payload })
    expect(submit.attributes('disabled')).toBeDefined()
    expect(text.attributes('disabled')).toBeDefined()
    await retry()
    expect(attempts[1]).toEqual({ ...attempts[0], replay: true })
    expect(writes).toHaveLength(1)
    expect(wrapper.text()).toContain('原操作已确认完成')
  })

  it('keeps the same request available when checking the unknown outcome fails', async () => {
    const { wrapper, text, dialog, retry, submitWithError } = await openForm('dispatch')
    await submitWithError()
    failRefresh = true
    await dialog.findAll('button').find(button => button.text() === '刷新核对')!.trigger('click')
    await flushPromises()
    expect(text.attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('派工结果未知')
    expect(attempts).toHaveLength(1)
    failRefresh = false
    await retry()
    expect(attempts).toHaveLength(2)
    expect(attempts[1]).toEqual({ ...attempts[0], replay: true })
    expect(writes).toHaveLength(1)
    expect(wrapper.text()).toContain('原操作已确认完成')
  })

  it('keeps reassignment locked across same-status refresh and failed refresh until same-key replay succeeds', async () => {
    const { wrapper, text, dialog, retry, submitWithError } = await openForm('reassign')
    await submitWithError()
    expect(writes).toHaveLength(1)
    expect(text.attributes('disabled')).toBeDefined()
    expect(wrapper.get('input[type="checkbox"]').attributes('disabled')).toBeDefined()
    expect(dialog.getComponent(Select).props('disabled')).toBe(true)
    expect(wrapper.text()).toContain('改派结果未知')
    await dialog.findAll('button').find(button => button.text() === '刷新核对')!.trigger('click')
    await flushPromises()
    expect(useTicketsStore(pinia).detail?.status).toBe('DISPATCHED')
    expect(text.attributes('disabled')).toBeDefined()
    failRefresh = true
    await dialog.findAll('button').find(button => button.text() === '刷新核对')!.trigger('click')
    await flushPromises()
    expect(text.attributes('disabled')).toBeDefined()
    failRefresh = false
    await retry()
    expect(attempts).toHaveLength(2)
    expect(attempts[1]).toEqual({ ...attempts[0], replay: true })
    expect(writes).toHaveLength(1)
    expect(wrapper.text()).toContain('原操作已确认完成')
  })

  it.each(['route', 'session'] as const)('ignores a lost response after %s changes', async boundary => {
    let failLost!: () => void
    apiClient.defaults.adapter = async config => {
      if (config.method === 'get' && config.url === '/tickets/5/operation-fence') return response(config, fence)
      if (config.method === 'get' && config.url === '/health') {
        return response(config, { upload_limits: { max_file_bytes: 15728640, max_files: 10, ai_request_timeout_ms: 690000 } })
      }
      if (config.method === 'get' && (config.url === '/tickets/5' || config.url === '/tickets/6')) {
        const id = config.url === '/tickets/5' ? 5 : 6
        return response(config, ticketDetail(id, 'DISPATCHED', [existingDispatch(id)]))
      }
      if (config.method === 'get' && config.url === '/tickets/5/dispatch-candidates') {
        return response(config, { candidates: [{ account_id: 7, username: 'one', full_name: '维修员甲', scope_authorization_id: 11, active_dispatch_count: 0, max_active_dispatch: 5, recommend_score: 0.9 }], excluded: [] })
      }
      if (config.method !== 'post' || config.url !== '/tickets/5/reassign') throw new Error(`Unexpected request: ${config.method} ${config.url}`)
      expect(JSON.parse(String(config.data))).toMatchObject({ technician_account_id: 7, scope_authorization_id: 11, reason: '原人员请假' })
      expect(isValidIdempotencyKey(String(config.headers.get('Idempotency-Key')))).toBe(true)
      return new Promise((_resolve, reject) => { failLost = () => reject(new AxiosError('Lost', 'ERR_NETWORK', config)) })
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/tickets/:ticketId', component: TicketDetailView },
      { path: '/tickets', component: { template: '<div />' } },
    ] })
    await router.push('/tickets/5')
    await router.isReady()
    const wrapper = mount(TicketDetailView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue] } })
    await flushPromises()
    await wrapper.get('[data-testid="escalation-reassign-btn"]').trigger('click')
    await flushPromises()
    const dialog = wrapper.get('[role="dialog"][aria-label="改派 / 超时升级改派"]')
    await dialog.get('.arco-select').trigger('click')
    await flushPromises()
    const option = Array.from(dialog.element.querySelectorAll<HTMLElement>('.arco-select-option')).find(item => item.textContent?.includes('维修员甲') && !item.closest('[style*="display: none"]'))
    expect(option).toBeDefined()
    option!.click()
    await flushPromises()
    await dialog.get('textarea[placeholder="请填写改派或超时升级改派原因"]').setValue('原人员请假')
    const submit = dialog.findAll('button').find(button => button.text() === '确认改派')!
    expect(submit.attributes('disabled')).toBeUndefined()
    await submit.trigger('click')
    await vi.waitFor(() => expect(failLost).toBeTypeOf('function'))
    if (boundary === 'route') await router.push('/tickets/6')
    else useAuthStore(pinia).clearSession()
    await flushPromises()
    failLost()
    await flushPromises()
    expect(wrapper.text()).not.toContain('改派结果未知')
    if (boundary === 'session') expect(useTicketsStore(pinia).ticketIntents[5]).toBeUndefined()
    else {
      expect(useTicketsStore(pinia).ticketIntents[5]).toMatchObject({ kind: 'reassign', phase: 'unknown' })
      await router.push('/tickets/5')
      await flushPromises()
      expect(wrapper.text()).toContain('结果未知')
      expect(wrapper.text()).toContain('原样重试')
    }
  })

  it.each(['remark', 'candidate'] as const)('uses a fresh key after changing %s following a definite rejection', async field => {
    failFirst = 'rejected'
    const { wrapper, text, submit, choose, submitWithError } = await openForm('dispatch')
    await submitWithError('DISPATCH_TECHNICIAN_NOT_ELIGIBLE')
    const first = attempts[0]
    expect(writes).toHaveLength(0)
    if (field === 'remark') await text.setValue('改为夜间断电')
    else await choose('维修员乙')
    await submit.trigger('click')
    const successMessage = field === 'remark' ? '已派工给 维修员甲' : '已派工给 维修员乙'
    await vi.waitFor(() => expect(wrapper.text()).toContain(successMessage))
    expect(attempts).toHaveLength(2)
    expect(attempts[1].key).not.toBe(first.key)
    expect(isValidIdempotencyKey(attempts[1].key)).toBe(true)
    expect(attempts[1].replay).toBe(false)
    expect(attempts[1].payload).toEqual({ ...first.payload, ...(field === 'remark' ? { remark: '改为夜间断电' } : { technician_account_id: 8, scope_authorization_id: 12 }) })
    expect(writes).toHaveLength(1)
  })
})
