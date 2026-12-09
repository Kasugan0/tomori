import { webcrypto } from 'node:crypto'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ArcoVue from '@arco-design/web-vue'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { setConfirmContext } from '@/shared/confirm'
import { createMemoryHistory, createRouter } from 'vue-router'
import TicketDetailView from '@/views/tickets/TicketDetailView.vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useInspectionStore } from '@/stores/inspection'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { useMetadataStore } from '@/stores/metadata'
import type { AuthMeOut, DispatchRecordOut, FaultTicketDetailOut, RoleCode, TicketStatus } from '@/shared/types'

let originalAdapter: typeof apiClient.defaults.adapter
let savedAuth: ReturnType<typeof useAuthStore>['$state']
let savedInspection: ReturnType<typeof useInspectionStore>['$state']
let savedBanner: ReturnType<typeof useErrorBannerStore>['$state']
let savedMetadata: ReturnType<typeof useMetadataStore>['$state']
let savedStorage: Array<[string, string]>
let savedTitle: string
const fixtureTime = '2026-01-01T00:00:00Z'
const regionId = 1
let ticketStatus: TicketStatus = 'PENDING_ACCEPTANCE'
let reviewDetail: Partial<Pick<FaultTicketDetailOut, 'manual_review_reason' | 'rework_count' | 'rework_orders' | 'dispatch_reject_count' | 'timeline'>>
let authenticatedRole: RoleCode

function currentAccount(): AuthMeOut {
  const id = { INSPECTOR: 1, ADMIN: 2, TECHNICIAN: 7 }[authenticatedRole]
  const scopeType = { INSPECTOR: 'INSPECT', ADMIN: 'MANAGE', TECHNICIAN: 'REPAIR' } as const
  return {
    account: {
      id, username: authenticatedRole.toLowerCase(), full_name: '测试用户', employee_no: null,
      phone: null, email: null, status: 'ACTIVE', role_code: authenticatedRole, skills: [],
      max_active_dispatch: 5, token_version: 0, manager_account_id: null, last_login_at: null, created_at: fixtureTime,
    },
    role_code: authenticatedRole,
    scope_authorizations: [{
      id, account_id: id, region_id: regionId, scope_type: scopeType[authenticatedRole], is_active: true,
      valid_from: fixtureTime, valid_to: null, granted_by_account_id: null, remark: null, created_at: fixtureTime,
    }],
  }
}

function activeDispatches(): DispatchRecordOut[] {
  if (ticketStatus !== 'DISPATCHED' && ticketStatus !== 'IN_REPAIR') return []
  const accepted = ticketStatus === 'IN_REPAIR'
  return [{
    id: 10, ticket_id: 5, region_id: regionId, rework_order_id: null, technician_account_id: 8,
    scope_authorization_id: 12, dispatched_by_account_id: 2, dispatch_mode: 'MANUAL',
    status: accepted ? 'ACCEPTED' : 'PENDING_ACCEPT', recommend_score: null, dispatched_at: fixtureTime,
    accept_deadline_at: '2026-01-02T00:00:00Z', accepted_at: accepted ? fixtureTime : null,
    rejected_at: null, reject_reason: null, completed_at: null, escalated_at: null, escalate_reason: null,
    cancelled_at: null, created_at: fixtureTime,
  }]
}
let ticketPriority = 'P2'
let rejectRefresh = false
let calls: Array<{ method: string | undefined, url: string, body: unknown }>

enableAutoUnmount(afterEach)
beforeEach(() => {
  vi.stubGlobal('crypto', webcrypto)
  originalAdapter = apiClient.defaults.adapter
  savedAuth = { ...useAuthStore(pinia).$state }
  savedInspection = { ...useInspectionStore(pinia).$state }
  savedBanner = { ...useErrorBannerStore(pinia).$state }
  savedMetadata = { ...useMetadataStore(pinia).$state }
  savedTitle = document.title
  savedStorage = Array.from({ length: sessionStorage.length }, (_, index) => {
    const key = sessionStorage.key(index)!
    return [key, sessionStorage.getItem(key)!] as [string, string]
  })
  sessionStorage.removeItem('tomori:ticket-operations:v1:1')
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
  ticketStatus = 'PENDING_ACCEPTANCE'
  reviewDetail = {}
  ticketPriority = 'P2'
  rejectRefresh = false
  calls = []
  useInspectionStore(pinia).reset()
  const auth = useAuthStore(pinia)
  auth.clearSession()
  auth.token = 'token'
  authenticatedRole = 'INSPECTOR'
  apiClient.defaults.adapter = async config => {
    const url = config.url ?? ''
    const body = typeof config.data === 'string' ? JSON.parse(config.data) : config.data
    calls.push({ method: config.method, url, body })
    if (url === '/tickets/5' && rejectRefresh && calls.some(call => call.url.endsWith('/acceptance'))) {
      const response: AxiosResponse = { data: { error: { code: 'SERVER_ERROR', message: '刷新失败' } }, status: 500, statusText: 'Server Error', headers: new AxiosHeaders(), config }
      throw new AxiosError('failed', undefined, config, undefined, response)
    }
    if (url === '/health') return { data: { upload_limits: { max_file_bytes: 15 * 1024 * 1024, max_files: 10, ai_request_timeout_ms: 690000 } }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    let data: unknown = { id: 5, ticket_no: 'T-5', title: '路灯损坏', description: '现场', status: ticketStatus, priority: ticketPriority, fault_type: 'LAMP_OUT', reporter_account_id: 1, lighting_point_id: 2, region_id: regionId, rework_count: 0, is_sla_overdue: false, evidences: [], rework_orders: [], repair_processes: [], dispatches: activeDispatches(), acceptances: [], timeline: [], created_at: fixtureTime, ...reviewDetail }
    if (url === '/auth/me' && config.method === 'get') data = currentAccount()
    if (url.endsWith('/evidences') && config.method === 'post') data = [{ id: 99, evidence_type: (body as FormData).get('evidence_type') }]
    if (url.endsWith('/dispatch-candidates')) data = { candidates: [{ account_id: 7, username: 'tech', full_name: '维修员', scope_authorization_id: 11, active_dispatch_count: 0, max_active_dispatch: 5, recommend_score: 0.9 }], excluded: [] }
    if (url.endsWith('/dispatch') || url.endsWith('/reassign')) { ticketStatus = 'DISPATCHED'; data = { id: 12, ticket_id: 5, ticket_status: ticketStatus } }
    if (url.endsWith('/cancel')) { ticketStatus = 'CANCELLED'; data = { id: 5, status: ticketStatus } }
    if (url.endsWith('/review-resolve')) { ticketStatus = body.resolution === 'SPECIAL_CLOSE' ? 'CLOSED' : 'PENDING_DISPATCH'; data = { id: 5, status: ticketStatus } }
    if (url.endsWith('/regrade')) { ticketPriority = body.priority; data = { id: 5, status: ticketStatus, priority: ticketPriority } }
    if (url.endsWith('/acceptance')) {
      ticketStatus = body.decision === 'APPROVED' ? 'CLOSED' : 'REWORK_PENDING_DISPATCH'
      data = { decision: body.decision, ticket: { id: 5, status: ticketStatus }, rework_order: body.decision === 'REJECTED' ? { id: 8, round_no: 1, rework_no: 'RW-1', requires_manual_review: false } : null }
    }
    if (url === '/tickets/5/operation-fence' && config.method === 'get') data = { version: 1, epoch: '11111111-1111-4111-8111-111111111111', generation: '7' }
    return { data, status: url === '/tickets/5/dispatch' && config.method === 'post' ? 201 : 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
})
afterEach(() => {
  try {
    Object.assign(useAuthStore(pinia).$state, savedAuth)
    Object.assign(useInspectionStore(pinia).$state, savedInspection)
    Object.assign(useErrorBannerStore(pinia).$state, savedBanner)
    Object.assign(useMetadataStore(pinia).$state, savedMetadata)
  } finally {
    apiClient.defaults.adapter = originalAdapter
    sessionStorage.clear()
    savedStorage.forEach(([key, value]) => sessionStorage.setItem(key, value))
    document.title = savedTitle
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  }
})

async function openTicket() {
  await useAuthStore(pinia).loadMe()
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/tickets/:ticketId', component: TicketDetailView },
    { path: '/tickets', component: { template: '<div />' } },
    { path: '/inspection/new', component: { template: '<div />' } },
  ] })
  await router.push('/tickets/5')
  await router.isReady()
  const wrapper = mount(TicketDetailView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
  setConfirmContext(wrapper.vm.$.appContext)
  await flushPromises()
  return wrapper
}

async function respond(title: string, text: string) {
  const findDialog = () => document.querySelector(`[role="dialog"][aria-label="${title}"]`)
  await vi.waitFor(() => expect(findDialog()?.contains(document.activeElement)).toBe(true))
  const dialog = findDialog()!
  const button = Array.from(dialog.querySelectorAll('button')).find(item => item.textContent?.trim() === text)
  expect(button).toBeDefined()
  button!.click()
  await vi.waitFor(() => expect(dialog.isConnected).toBe(false))
  await flushPromises()
}

async function choose(wrapper: ReturnType<typeof mount>, labelText: string, optionText: string) {
  const label = wrapper.findAll('label').find(item => item.text().startsWith(labelText))!
  expect(label).toBeDefined()
  expect(Array.from((label.get('input').element as HTMLInputElement).labels ?? [])).toContain(label.element)
  const select = label.get('.arco-select')
  await select.trigger('click')
  await flushPromises()
  const option = Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option')).find(item => item.textContent?.includes(optionText) && !item.closest('[style*="display: none"]'))
  expect(option).toBeDefined()
  option!.click()
  await flushPromises()
}

describe('ticket detail manual review notice', () => {
  it.each([
    ['rework_threshold_exceeded', '返修次数已超限'],
    ['dispatch_reject_threshold_exceeded', '累计拒单次数已超限'],
    ['需要专业人员排查漏电', '维修员异常升级：需要专业人员排查漏电'],
    [null, '未提供复核原因'],
  ])('shows the current review reason from the ticket detail response (%s)', async (reason, label) => {
    ticketStatus = 'MANUAL_REVIEW'
    reviewDetail = { manual_review_reason: reason, rework_count: 2, dispatch_reject_count: 3 }
    const wrapper = await openTicket()

    expect(calls).toContainEqual({ method: 'get', url: '/tickets/5', body: undefined })
    expect(wrapper.get('[data-testid="workorder-manual-review-notice"]').text())
      .toBe(`工单已进入「等待管理员人工复核」状态（${label}）`)
    expect(wrapper.get('[data-testid="workorder-detail-rework-count"]').element.parentElement?.textContent?.trim()).toBe('2')
  })

  it('preserves a technician reason that matches a threshold code', async () => {
    ticketStatus = 'MANUAL_REVIEW'
    reviewDetail = {
      manual_review_reason: 'rework_threshold_exceeded',
      timeline: [
        { id: 1, action: 'ACCEPTANCE_REJECTED', actor_username: 'inspector', actor_role_code: 'INSPECTOR', business_snapshot_json: { from_status: 'PENDING_ACCEPTANCE', to_status: 'MANUAL_REVIEW' }, created_at: fixtureTime },
        { id: 2, action: 'DISPATCH_ESCALATED', actor_username: 'technician', actor_role_code: 'TECHNICIAN', business_snapshot_json: { from_status: 'IN_REPAIR', to_status: 'MANUAL_REVIEW' }, created_at: fixtureTime },
      ],
    }
    const wrapper = await openTicket()

    expect(wrapper.get('[data-testid="workorder-manual-review-notice"]').text())
      .toContain('维修员异常升级：rework_threshold_exceeded')
    expect(wrapper.text()).not.toContain('返修次数已超限')
  })

  it.each(['CLOSED', 'PENDING_DISPATCH'] as const)('keeps a resolved rework in history for %s', async status => {
    ticketStatus = status
    reviewDetail = {
      manual_review_reason: null,
      rework_count: 1,
      rework_orders: [{
        id: 8, rework_no: 'RW-1', ticket_id: 5, source_acceptance_id: 6, round_no: 1,
        region_id: regionId, status: 'CLOSED_BY_REVIEW', reject_reason: '照明仍未恢复',
        requires_manual_review: true, manual_review_decided_by_account_id: 2,
        manual_review_decided_at: fixtureTime,
        manual_review_decision: status === 'CLOSED' ? 'SPECIAL_CLOSE' : 'APPROVE_REASSIGN',
        manual_review_note: null, closed_at: fixtureTime, created_at: fixtureTime, updated_at: fixtureTime,
      }],
    }
    const wrapper = await openTicket()

    expect(wrapper.find('[data-testid="workorder-manual-review-notice"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="workorder-detail-rework-count"]').element.parentElement?.textContent?.trim()).toBe('1')
    expect(wrapper.get('[data-testid="rework-item-0"]').text()).toContain('复核结案')
    expect(wrapper.text()).not.toContain('超阈值')
  })
})

describe('ticket detail actions', () => {
  it('keeps the dispatch modal open while pending and mounts its dropdown inside the dialog', async () => {
    ticketStatus = 'PENDING_DISPATCH'
    authenticatedRole = 'ADMIN'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let rejectDispatch!: (error: Error) => void
    apiClient.defaults.adapter = async config => {
      if (config.url === '/tickets/5/dispatch') {
        calls.push({ method: config.method, url: config.url, body: JSON.parse(String(config.data)) })
        return new Promise((_resolve, reject) => { rejectDispatch = reject })
      }
      const response = await next(config)
      if (config.url?.endsWith('/dispatch-candidates')) response.data.excluded = [{ account_id: 9, username: 'busy', full_name: '满载人员', reason: 'MAX_ACTIVE_DISPATCH', active_dispatch_count: 5, max_active_dispatch: 5 }]
      return response
    }
    const wrapper = await openTicket()
    await wrapper.findAll('button').find(button => button.text() === '立即派工')!.trigger('click')
    await flushPromises()
    const dialog = wrapper.get('[role="dialog"][aria-label="指派区域授权维修员"]')
    const modal = wrapper.findAllComponents(AccessibleModal).find(item => item.props('title') === '指派区域授权维修员')!
    await dialog.get('.arco-select').trigger('click')
    await flushPromises()
    const options = Array.from(dialog.element.querySelectorAll<HTMLElement>('.arco-select-option'))
    expect(options.length).toBe(2)
    const disabled = options.find(item => item.textContent?.includes('满载人员'))!
    expect(disabled.classList.contains('arco-select-option-disabled')).toBe(true)
    disabled.click()
    await flushPromises()
    expect(dialog.findAll('button').find(button => button.text() === '确认派工')!.attributes('disabled')).toBeDefined()
    options.find(item => item.textContent?.includes('维修员'))!.click()
    await flushPromises()
    const submit = dialog.findAll('button').find(button => button.text() === '确认派工')!
    await submit.trigger('click')
    await vi.waitFor(() => expect(calls.filter(call => call.url === '/tickets/5/dispatch')).toHaveLength(1))
    document.documentElement.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    const backdrop = dialog.get('.arco-modal-wrapper')
    await backdrop.trigger('mousedown')
    await backdrop.trigger('click')
    await flushPromises()
    expect(modal.props('visible')).toBe(true)
    expect(modal.emitted('update:visible') ?? []).not.toContainEqual([false])
    await submit.trigger('click')
    expect(calls.filter(call => call.url === '/tickets/5/dispatch')).toHaveLength(1)
    rejectDispatch(new Error('派工失败'))
    await flushPromises()
    expect(modal.props('visible')).toBe(true)
    wrapper.unmount()
  })

  it.each(['route', 'session'] as const)('closes the unavailable draft modal when %s changes', async boundary => {
    ticketStatus = 'AI_CANDIDATE_PENDING'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/6') response.data = { ...response.data, id: 6, ticket_no: 'T-6', status: 'PENDING_DISPATCH' }
      return response
    }
    const wrapper = await openTicket()
    const modal = wrapper.findAllComponents(AccessibleModal).find(item => item.props('title') === '无法恢复草稿')!
    await wrapper.findAll('button').find(button => button.text() === '逐条处置候选')!.trigger('click')
    await flushPromises()
    expect(modal.props('visible')).toBe(true)
    expect(wrapper.find('[role="dialog"][aria-label="无法恢复草稿"]').exists()).toBe(true)
    if (boundary === 'route') await wrapper.vm.$router.push('/tickets/6')
    else useAuthStore(pinia).clearSession()
    await flushPromises()
    expect(modal.props('visible')).toBe(false)
    const dialog = wrapper.get('[role="dialog"][aria-label="无法恢复草稿"]')
    dialog.get('.arco-modal').trigger('transitionend')
    await vi.waitFor(() => expect(dialog.attributes('style')).toContain('display: none'))
    wrapper.unmount()
  })

  it.each(['route', 'session'] as const)('does not resume a draft if %s changes while confirmation is open', async boundary => {
    ticketStatus = 'AI_CANDIDATE_PENDING'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/5' && config.method === 'get') response.data = { ...response.data, evidences: [{ id: 10, evidence_type: 'INSPECTION_PHOTO', analysis_id: 'analysis-1', ai_result_json: { image_width: 100, image_height: 100, image_quality: { quality_grade: 'pass', warnings: [] }, candidates: [{ candidate_id: 'c1', is_fault_candidate: true, candidate_fault_type: 'LAMP_OUT', raw_class: 'lamp_out', fused_confidence: 0.9, bbox_norm: [0.1, 0.2, 0.5, 0.8] }] } }] }
      if (config.url === '/tickets/6') response.data = { ...response.data, id: 6, ticket_no: 'T-6', status: 'PENDING_DISPATCH' }
      return response
    }
    const inspection = useInspectionStore(pinia)
    inspection.description = '尚未保存的现场备注'
    const wrapper = await openTicket()
    await wrapper.findAll('button').find(button => button.text() === '逐条处置候选')!.trigger('click')
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="恢复草稿"]')).not.toBeNull())
    if (boundary === 'route') {
      await wrapper.vm.$router.push('/tickets/6')
      await flushPromises()
      await respond('恢复草稿', '确认')
      expect(wrapper.vm.$router.currentRoute.value.path).toBe('/tickets/6')
    } else {
      useAuthStore(pinia).clearSession()
      await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="恢复草稿"]')).toBeNull())
    }
    expect(inspection.description).toBe(boundary === 'session' ? '' : '尚未保存的现场备注')
    expect(inspection.draftTicket).toBeNull()
    expect(calls.some(call => call.method !== 'get')).toBe(false)
    wrapper.unmount()
  })

  it('saves a candidate draft with optional description and note cleared', async () => {
    ticketStatus = 'AI_CANDIDATE_PENDING'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/5' && config.method === 'get') response.data = { ...response.data, description: null }
      return response
    }
    const wrapper = await openTicket()
    expect((wrapper.get('textarea[placeholder="可补充现场位置、灯杆状况等说明"]').element as HTMLTextAreaElement).value).toBe('')
    await wrapper.findAll('button').find(button => button.text() === '保存草稿修改')!.trigger('click')
    await flushPromises()
    expect(calls.find(call => call.method === 'patch' && call.url === '/tickets/5')?.body).toMatchObject({ description: null, manual_note: null, fault_type: 'LAMP_OUT' })
    wrapper.unmount()
  })

  it('keeps an unsaved inspection when resuming a draft is cancelled', async () => {
    ticketStatus = 'AI_CANDIDATE_PENDING'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/5' && config.method === 'get') response.data = { ...response.data, evidences: [{ id: 10, evidence_type: 'INSPECTION_PHOTO', analysis_id: 'analysis-1', ai_result_json: { candidates: [{ candidate_id: 'c1', is_fault_candidate: true, candidate_fault_type: 'LAMP_OUT', raw_class: 'lamp_out', fused_confidence: 0.9, bbox_norm: [0.1, 0.2, 0.5, 0.8] }] } }] }
      return response
    }
    const inspection = useInspectionStore(pinia)
    inspection.description = '尚未保存的现场备注'
    const wrapper = await openTicket()
    await wrapper.findAll('button').find(button => button.text() === '逐条处置候选')!.trigger('click')
    await respond('恢复草稿', '取消')
    expect(inspection.description).toBe('尚未保存的现场备注')
    expect(inspection.draftTicket).toBeNull()
    expect(wrapper.vm.$router.currentRoute.value.path).toBe('/tickets/5')
    expect(calls.some(call => call.method !== 'get')).toBe(false)
    wrapper.unmount()
  })

  it('does not resolve a manual review after evidence upload if the detail refresh fails', async () => {
    ticketStatus = 'MANUAL_REVIEW'
    authenticatedRole = 'ADMIN'
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let uploaded = false
    apiClient.defaults.adapter = async config => {
      if (config.url === '/tickets/5' && config.method === 'get' && uploaded) {
        const response: AxiosResponse = { data: { error: { code: 'SERVER_ERROR', message: '详情刷新失败' } }, status: 500, statusText: 'Error', headers: new AxiosHeaders(), config }
        throw new AxiosError('failed', undefined, config, undefined, response)
      }
      const response = await next(config)
      if (config.url === '/tickets/5/evidences' && config.method === 'post') uploaded = true
      return response
    }
    const wrapper = await openTicket()
    await wrapper.get('input[value="SPECIAL_CLOSE"]').setValue(true)
    await wrapper.get('[data-testid="escalation-resolve-reason-input"]').setValue('已多次督促并核实处理结果')
    await wrapper.get('[data-testid="escalation-urged-at-input"]').setValue('2026-01-02T10:30')
    await wrapper.get('[data-testid="escalation-urged-unit-input"]').setValue('维护单位')
    const input = wrapper.get('[data-testid="escalation-urge-evidence-input"]')
    expect(((input.element as HTMLInputElement).labels?.[0]?.textContent ?? '')).toContain('督促凭证附件')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'proof.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('[data-testid="escalation-resolve-btn"]').trigger('click')
    await respond('确认复核裁决', '确认裁决')
    expect(calls.filter(call => call.url === '/tickets/5/evidences' && call.method === 'post')).toHaveLength(1)
    expect(calls.some(call => call.url.endsWith('/review-resolve'))).toBe(false)
    expect(wrapper.text()).toContain('工单详情需要刷新')
    expect(wrapper.findAll('button').find(button => button.text() === '重新加载详情')!.attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('requires a refresh before acceptance when photo upload succeeds but detail reload fails', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let uploaded = false
    apiClient.defaults.adapter = async config => {
      if (config.url === '/tickets/5' && config.method === 'get' && uploaded) {
        const response: AxiosResponse = { data: { error: { code: 'SERVER_ERROR', message: '详情刷新失败' } }, status: 500, statusText: 'Error', headers: new AxiosHeaders(), config }
        throw new AxiosError('failed', undefined, config, undefined, response)
      }
      const response = await next(config)
      if (config.url === '/tickets/5/evidences' && config.method === 'post') uploaded = true
      return response
    }
    const wrapper = await openTicket()
    const input = wrapper.get('.acceptance-action-panel input[type="file"]')
    expect(((input.element as HTMLInputElement).labels?.[0]?.textContent ?? '')).toContain('可选上传验收照片')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'proof.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('[data-testid="accept-pass-btn"]').trigger('click')
    await wrapper.get('[data-testid="accept-submit-btn"]').trigger('click')
    await respond('确认验收通过', '确认通过')
    expect(calls.filter(call => call.url === '/tickets/5/evidences' && call.method === 'post')).toHaveLength(1)
    expect(calls.some(call => call.url === '/tickets/5/acceptance')).toBe(false)
    expect(wrapper.text()).toContain('照片上传成功，请重新加载后继续提交验收')
    expect(wrapper.text()).toContain('工单详情需要刷新')
    expect(wrapper.findAll('button').find(button => button.text() === '重新加载详情')!.attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('allows retrying a failed technician lookup without submitting a dispatch', async () => {
    ticketStatus = 'PENDING_DISPATCH'
    authenticatedRole = 'ADMIN'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let first = true
    apiClient.defaults.adapter = async config => {
      if (config.url?.endsWith('/dispatch-candidates') && first) {
        first = false
        const response: AxiosResponse = { data: { error: { code: 'SERVICE_UNAVAILABLE', message: '维修员列表暂不可用' } }, status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(), config }
        throw new AxiosError('unavailable', undefined, config, undefined, response)
      }
      return next(config)
    }
    const wrapper = await openTicket()
    await wrapper.findAll('button').find(button => button.text() === '立即派工')!.trigger('click')
    await flushPromises()
    expect(useErrorBannerStore(pinia).banner?.code).toBe('SERVICE_UNAVAILABLE')
    const dialog = wrapper.get('[role="dialog"][aria-label="指派区域授权维修员"]')
    expect(dialog.findAll('button').find(button => button.text() === '确认派工')!.attributes('disabled')).toBeDefined()
    expect(calls.some(call => call.url === '/tickets/5/dispatch')).toBe(false)
    await dialog.findAll('button').find(button => button.text() === '取消')!.trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '立即派工')!.trigger('click')
    await flushPromises()
    await choose(wrapper, '选择维修员', '维修员 (tech)')
    expect(dialog.findAll('button').find(button => button.text() === '确认派工')!.attributes('disabled')).toBeUndefined()
    expect(calls.some(call => call.url === '/tickets/5/dispatch')).toBe(false)
    wrapper.unmount()
  })

  it.each([
    ['INSPECTOR', 'PENDING_ACCEPTANCE', true, null],
    ['ADMIN', 'PENDING_ACCEPTANCE', false, false],
    ['TECHNICIAN', 'PENDING_ACCEPTANCE', false, null],
    ['INSPECTOR', 'CLOSED', false, null],
    ['ADMIN', 'DISPATCHED', false, true],
    ['ADMIN', 'IN_REPAIR', false, false],
    ['ADMIN', 'PENDING_DISPATCH', false, false],
  ] as const)('gates acceptance and reassignment for %s on %s', async (role, state, acceptance, reassign) => {
    ticketStatus = state
    authenticatedRole = role
    const wrapper = await openTicket()
    expect(wrapper.find('[data-testid="accept-submit-btn"]').exists()).toBe(acceptance)
    const button = wrapper.find('[data-testid="escalation-reassign-btn"]')
    if (reassign === null) expect(button.exists()).toBe(false)
    else expect(button.attributes('disabled') === undefined).toBe(reassign)
    expect(calls.some(call => call.method !== 'get')).toBe(false)
    wrapper.unmount()
  })

  it('shows the recorded reason and time for a cancelled ticket', async () => {
    ticketStatus = 'CANCELLED'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/5' && config.method === 'get') response.data = { ...response.data, cancel_reason: '重复报障', cancelled_at: '2026-01-02T10:30:00Z' }
      return response
    }
    const wrapper = await openTicket()
    expect(wrapper.text()).toContain('撤销原因：重复报障')
    expect(wrapper.get('.status-note-box .cell-sub').text()).not.toBe('')
    expect(wrapper.find('[data-testid="accept-submit-btn"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('does not approve the previous ticket after navigation during confirmation', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/6') response.data = { ...response.data, id: 6, ticket_no: 'T-6', title: '另一张工单' }
      return response
    }
    const wrapper = await openTicket()
    await wrapper.get('[data-testid="accept-pass-btn"]').trigger('click')
    await wrapper.get('[data-testid="accept-submit-btn"]').trigger('click')
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="确认验收通过"]')).not.toBeNull())
    await wrapper.vm.$router.push('/tickets/6')
    await flushPromises()
    expect(wrapper.text()).toContain('另一张工单')
    await respond('确认验收通过', '确认通过')
    expect(calls.some(call => call.url.endsWith('/acceptance'))).toBe(false)
    expect(wrapper.text()).toContain('另一张工单')
    wrapper.unmount()
  })

  it('retains an acceptance photo when uploading fails and permits retry', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      if (config.url === '/tickets/5/evidences' && config.method === 'post') {
        calls.push({ method: config.method, url: config.url, body: config.data })
        const response: AxiosResponse = { data: { error: { code: 'SERVICE_UNAVAILABLE', message: '上传暂不可用' } }, status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(), config }
        throw new AxiosError('unavailable', undefined, config, undefined, response)
      }
      return next(config)
    }
    const wrapper = await openTicket()
    const input = wrapper.get('.acceptance-action-panel input[type="file"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'retry.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    const upload = wrapper.findAll('button').find(button => button.text() === '立即上传 (1 张)')!
    await upload.trigger('click')
    await flushPromises()
    expect(useErrorBannerStore(pinia).banner?.code).toBe('SERVICE_UNAVAILABLE')
    expect(wrapper.text()).toContain('retry.png')
    const retry = wrapper.findAll('button').find(button => button.text() === '立即上传 (1 张)')!
    expect(retry.attributes('disabled')).toBeUndefined()
    apiClient.defaults.adapter = next
    await retry.trigger('click')
    await flushPromises()
    const uploads = calls.filter(call => call.url === '/tickets/5/evidences' && call.method === 'post')
    expect(uploads).toHaveLength(2)
    expect((uploads[1].body as FormData).get('files')).toMatchObject({ name: 'retry.png' })
    expect(calls.some(call => call.url === '/tickets/5/acceptance')).toBe(false)
    wrapper.unmount()
  })

  it('retains reassignment details when the server rejects the candidate', async () => {
    ticketStatus = 'DISPATCHED'
    authenticatedRole = 'ADMIN'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      if (config.url === '/tickets/5/reassign') {
        calls.push({ method: config.method, url: config.url, body: JSON.parse(String(config.data)) })
        const response: AxiosResponse = { data: { error: { code: 'DISPATCH_TECHNICIAN_NOT_ELIGIBLE', message: '维修员不再符合条件', message_key: 'error.rejected', timestamp: '2026-01-01T00:00:00Z', details: null, request_id: 'req-1' } }, status: 422, statusText: 'Unprocessable Entity', headers: new AxiosHeaders({ 'x-request-id': 'req-1' }), config }
        throw new AxiosError('rejected', undefined, config, undefined, response)
      }
      return next(config)
    }
    const wrapper = await openTicket()
    await wrapper.get('[data-testid="escalation-reassign-btn"]').trigger('click')
    await flushPromises()
    await choose(wrapper, '选择新接单维修员', '维修员 (tech)')
    const reason = wrapper.get('textarea[placeholder="请填写改派或超时升级改派原因"]')
    await reason.setValue('原人员不可用')
    await wrapper.findAll('button').find(button => button.text() === '确认改派')!.trigger('click')
    await flushPromises()
    await vi.waitFor(() => expect(calls.filter(call => call.url === '/tickets/5/reassign' && call.method === 'post')).toHaveLength(1))
    await vi.waitFor(() => expect(useErrorBannerStore(pinia).banner?.code).toBe('DISPATCH_TECHNICIAN_NOT_ELIGIBLE'))
    expect((reason.element as HTMLTextAreaElement).value).toBe('原人员不可用')
    expect(wrapper.findAll('button').find(button => button.text() === '确认改派')!.attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('rejects a video selected as acceptance evidence without uploading it', async () => {
    const wrapper = await openTicket()
    const input = wrapper.get('input[type="file"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File(['video'], 'evidence.mp4', { type: 'video/mp4' })] })
    await input.trigger('change')
    await flushPromises()
    expect(wrapper.get('.tomori-field-error').text()).toContain('evidence.mp4')
    expect(wrapper.findAll('button').some(button => button.text().startsWith('立即上传'))).toBe(false)
    expect(calls.some(call => call.url.endsWith('/evidences') && call.method === 'post')).toBe(false)
    wrapper.unmount()
  })

  it('uses the recorded repair overdue stage when present', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/5' && config.method === 'get') response.data = { ...response.data, is_sla_overdue: true, overdue_stage: 'REPAIR', repair_deadline_at: '2000-01-01T00:00:00Z' }
      return response
    }
    const wrapper = await openTicket()
    expect(wrapper.get('[data-testid="workorder-sla-overdue-badge"]').text()).toBe('SLA 已标记超时（维修）')
    expect(wrapper.get('[data-overdue-stage]').attributes('data-overdue-stage')).toBe('REPAIR')
    expect(wrapper.get('[data-testid="workorder-detail-repair-deadline"]').attributes('data-overdue')).toBe('true')
    expect(wrapper.get('[data-testid="workorder-detail-response-deadline"]').attributes('data-overdue')).toBe('false')
    expect(wrapper.find('[data-testid="workorder-sla-deadline-passed"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('can cancel a reassignment and submit a subsequent escalation', async () => {
    ticketStatus = 'DISPATCHED'
    authenticatedRole = 'ADMIN'
    const wrapper = await openTicket()
    await wrapper.get('[data-testid="escalation-reassign-btn"]').trigger('click')
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '取消')!.trigger('click')
    expect(calls.some(call => call.url === '/tickets/5/reassign')).toBe(false)
    await wrapper.get('[data-testid="escalation-reassign-btn"]').trigger('click')
    await flushPromises()
    await choose(wrapper, '选择新接单维修员', '维修员 (tech)')
    const escalation = wrapper.findAll('label').find(label => label.text().includes('标记为超时/异常升级改派'))!
    await escalation.get('input[type="checkbox"]').setValue(true)
    await wrapper.get('textarea[placeholder="请填写改派或超时升级改派原因"]').setValue('原派工超时')
    await wrapper.findAll('button').find(button => button.text() === '确认改派')!.trigger('click')
    await flushPromises()
    await vi.waitFor(() => expect(calls.find(call => call.url === '/tickets/5/reassign')?.body).toEqual({ technician_account_id: 7, scope_authorization_id: 11, reason: '原派工超时', escalate: true }))
    wrapper.unmount()
  })

  it('clears an unfinished cancellation when the session changes', async () => {
    ticketStatus = 'PENDING_DISPATCH'
    const wrapper = await openTicket()
    await wrapper.get('[data-testid="workorder-cancel-reason-input"]').setValue('旧会话未提交的理由')
    const auth = useAuthStore(pinia)
    auth.clearSession()
    auth.token = 'new-token'
    await auth.loadMe()
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '刷新详情')!.trigger('click')
    await flushPromises()
    expect((wrapper.get('[data-testid="workorder-cancel-reason-input"]').element as HTMLTextAreaElement).value).toBe('')
    expect(wrapper.get('[data-testid="workorder-cancel-confirm-btn"]').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('shows a passed response deadline before the scan and the recorded stage after refreshing', async () => {
    ticketStatus = 'PENDING_DISPATCH'
    let scanned = false
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/5' && config.method === 'get') {
        response.data = {
          ...response.data,
          is_sla_overdue: scanned,
          overdue_stage: scanned ? 'RESPONSE' : null,
          response_deadline_at: '2000-01-01T00:00:00Z',
          repair_deadline_at: '2999-01-01T00:00:00Z',
        }
      }
      return response
    }
    const wrapper = await openTicket()
    const badge = '[data-testid="workorder-sla-overdue-badge"]'
    const reminder = '[data-testid="workorder-sla-deadline-passed"]'
    const responseDeadline = '[data-testid="workorder-detail-response-deadline"]'
    expect(wrapper.get(reminder).text()).toBe('响应截止时间已过')
    expect(wrapper.find(badge).exists()).toBe(false)
    expect(wrapper.get(responseDeadline).attributes('data-overdue')).toBe('false')

    scanned = true
    await wrapper.findAll('button').find(button => button.text() === '刷新详情')!.trigger('click')
    await flushPromises()

    expect(calls.filter(call => call.method === 'get' && call.url === '/tickets/5')).toHaveLength(2)
    expect(wrapper.find(reminder).exists()).toBe(false)
    expect(wrapper.get(badge).text()).toBe('SLA 已标记超时（响应）')
    expect(wrapper.get(badge).attributes('data-overdue-stage')).toBe('RESPONSE')
    expect(wrapper.get(responseDeadline).attributes('data-overdue')).toBe('true')
    expect(wrapper.get('[data-testid="workorder-detail-repair-deadline"]').attributes('data-overdue')).toBe('false')
  })

  it('shows no deadline reminder for a closed ticket with expired deadlines', async () => {
    ticketStatus = 'CLOSED'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/5' && config.method === 'get') {
        response.data = { ...response.data, response_deadline_at: '2000-01-01T00:00:00Z', repair_deadline_at: '2000-01-01T00:00:00Z' }
      }
      return response
    }
    const wrapper = await openTicket()
    expect(wrapper.find('[data-testid="workorder-sla-deadline-passed"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="workorder-sla-overdue-badge"]').exists()).toBe(false)
  })

  it('shows repair, evidence, rework, dispatch and acceptance history', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/5' && config.method === 'get') response.data = {
        ...response.data,
        evidences: [{ id: 10, evidence_type: 'INSPECTION_PHOTO', created_at: '2026-01-01' }, { id: 11, evidence_type: 'REPAIR_PHOTO', created_at: '2026-01-01' }],
        point_code: 'P-2',
        rework_orders: [{ id: 6, rework_no: 'RW-6', round_no: 2, status: 'OPEN', requires_manual_review: true, reject_reason: '仍不亮', manual_review_decision: 'APPROVE_REASSIGN', manual_review_note: '继续处理', manual_review_decided_at: '2026-01-02T00:00:00Z' }],
        repair_processes: [{ id: 7, electrical_safety_checked: true, safety_checklist_json: { power_isolated: true }, arrived_at: '2026-01-01', safety_note: '断电', root_cause: '驱动故障', repair_summary: '更换驱动', materials: [{ material_name: '驱动', material_code: 'M-1', quantity: 1, unit: '个' }] }],
        dispatches: [{ id: 8, technician_full_name: '维修员', status: 'COMPLETED', dispatched_at: '2026-01-01', accept_deadline_at: '2026-01-01', reject_reason: '设备不足', escalate_reason: '需要封路' }, { id: 13, technician_account_id: 77, status: 'REJECTED', dispatched_at: '2026-01-01' }],
        acceptances: [{ id: 9, decision: 'REJECTED', accepted_at: '2026-01-01', comment: '仍不亮' }, { id: 14, decision: 'APPROVED', accepted_at: '2026-01-02', comment: '修复完成' }],
        timeline: [{ id: 10, action: 'REWORK_CREATED', actor_username: 'admin', actor_role_code: 'ADMIN', created_at: '2026-01-01' }, { id: 15, action: 'SLA_SCANNED', actor_username: null, created_at: '2026-01-02' }],
      }
      return response
    }
    const wrapper = await openTicket()
    expect(wrapper.get('[data-testid="rework-item-0"]').text()).toContain('RW-6')
    expect(wrapper.text()).toContain('驱动 (M-1) × 1 个')
    expect(wrapper.text()).toContain('维修员')
    expect(wrapper.text()).toContain('REWORK_CREATED')
    expect(wrapper.text()).toContain('INSPECTION_PHOTO')
    expect(wrapper.text()).toContain('REPAIR_PHOTO')
    expect(wrapper.text()).toContain('P-2')
    expect(wrapper.text()).toContain('维修员#77')
    expect(wrapper.text()).toContain('验收通过 (APPROVED)')
    expect(wrapper.text()).toContain('SLA_SCANNED')
    expect(wrapper.text()).toContain('SYSTEM')
    wrapper.unmount()
  })

  it('requires and uploads evidence for a special-close decision', async () => {
    ticketStatus = 'MANUAL_REVIEW'
    authenticatedRole = 'ADMIN'
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const wrapper = await openTicket()
    const reason = wrapper.get('[data-testid="escalation-resolve-reason-input"]')
    const focus = vi.spyOn(reason.element as HTMLTextAreaElement, 'focus')
    await wrapper.get('[data-testid="escalation-manual-review-btn"]').trigger('click')
    await flushPromises()
    expect(focus).toHaveBeenCalledOnce()
    await wrapper.get('input[value="SPECIAL_CLOSE"]').setValue(true)
    await reason.setValue('已多次督促并核实处理结果')
    await wrapper.get('[data-testid="escalation-urged-at-input"]').setValue('2026-01-02T10:30')
    await wrapper.get('[data-testid="escalation-urged-unit-input"]').setValue('维护单位')
    const submit = wrapper.get('[data-testid="escalation-resolve-btn"]')
    expect(submit.attributes('disabled')).toBeDefined()
    const input = wrapper.get('[data-testid="escalation-urge-evidence-input"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File(['video'], 'proof.mp4', { type: 'video/mp4' })] })
    await input.trigger('change')
    await flushPromises()
    expect(wrapper.text()).toContain('仅支持')
    expect(submit.attributes('disabled')).toBeDefined()
    expect(calls.some(call => call.url.endsWith('/review-resolve'))).toBe(false)
    const photo = new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'proof.png', { type: 'image/png' })
    Object.defineProperty(input.element, 'files', { configurable: true, value: [photo] })
    await input.trigger('change')
    await flushPromises()
    expect(submit.attributes('disabled')).toBeUndefined()
    await wrapper.get('.pending-file-item button').trigger('click')
    expect(submit.attributes('disabled')).toBeDefined()
    Object.defineProperty(input.element, 'files', { configurable: true, value: [photo] })
    await input.trigger('change')
    await flushPromises()
    expect(submit.attributes('disabled')).toBeUndefined()
    await submit.trigger('click')
    await respond('确认复核裁决', '确认裁决')
    const upload = calls.find(call => call.url === '/tickets/5/evidences')?.body as FormData
    expect(upload.get('evidence_type')).toBe('ACCEPTANCE_PHOTO')
    await vi.waitFor(() => expect(calls.find(call => call.url.endsWith('/review-resolve'))?.body).toEqual({ resolution: 'SPECIAL_CLOSE', reason: '已多次督促并核实处理结果', urged_at: new Date('2026-01-02T10:30').toISOString(), urged_unit: '维护单位', urge_evidence_ids: [99] }))
    wrapper.unmount()
  })

  it('uploads an acceptance photo early and excludes a removed pending photo', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const wrapper = await openTicket()
    const input = wrapper.get('.acceptance-action-panel input[type="file"]')
    const png = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([png], 'first.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '立即上传 (1 张)')!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('本会话已上传待绑定验收照片 1 张')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([png], 'removed.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('.acceptance-action-panel .pending-file-item button').trigger('click')
    expect(wrapper.text()).not.toContain('removed.png')
    await wrapper.get('[data-testid="accept-pass-btn"]').trigger('click')
    await wrapper.get('[data-testid="accept-submit-btn"]').trigger('click')
    await respond('确认验收通过', '确认通过')
    expect(calls.filter(call => call.url === '/tickets/5/evidences')).toHaveLength(1)
    await vi.waitFor(() => expect(calls.find(call => call.url === '/tickets/5/acceptance')?.body).toMatchObject({ decision: 'APPROVED', evidence_ids: [99] }))
    wrapper.unmount()
  })

  it('uploads a pending acceptance photo before binding it to approval', async () => {
    ticketStatus = 'PENDING_ACCEPTANCE'
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const wrapper = await openTicket()
    const input = wrapper.get('.acceptance-action-panel input[type="file"]')
    const photo = new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'accept.png', { type: 'image/png' })
    Object.defineProperty(input.element, 'files', { configurable: true, value: [photo] })
    await input.trigger('change')
    await flushPromises()
    expect(wrapper.text()).toContain('accept.png')
    await wrapper.get('[data-testid="accept-pass-btn"]').trigger('click')
    await wrapper.get('[data-testid="accept-submit-btn"]').trigger('click')
    await respond('确认验收通过', '确认通过')
    const upload = calls.find(call => call.url === '/tickets/5/evidences')?.body as FormData
    expect(upload.get('evidence_type')).toBe('ACCEPTANCE_PHOTO')
    expect((upload.get('files') as File).name).toBe('accept.png')
    await vi.waitFor(() => expect(calls.find(call => call.url === '/tickets/5/acceptance')?.body).toMatchObject({ decision: 'APPROVED', evidence_ids: [99] }))
    expect(wrapper.text()).toContain('验收已通过')
    wrapper.unmount()
  })

  it('loads eligible candidates and submits a manual dispatch', async () => {
    ticketStatus = 'PENDING_DISPATCH'
    authenticatedRole = 'ADMIN'
    const wrapper = await openTicket()
    await wrapper.findAll('button').find(button => button.text() === '立即派工')!.trigger('click')
    await flushPromises()
    const submit = wrapper.findAll('button').find(button => button.text() === '确认派工')!
    expect(submit.attributes('disabled')).toBeDefined()
    await choose(wrapper, '选择维修员', '维修员 (tech)')
    await wrapper.get('textarea[placeholder="可填写现场注意事项"]').setValue('现场断电')
    expect(submit.attributes('disabled')).toBeUndefined()
    await submit.trigger('click')
    await flushPromises()
    await vi.waitFor(() => expect(calls.find(call => call.url === '/tickets/5/dispatch')?.body).toEqual({ technician_account_id: 7, scope_authorization_id: 11, dispatch_mode: 'MANUAL', remark: '现场断电' }))
    expect(wrapper.text()).toContain('已派工给')
    wrapper.unmount()
  })

  it('requires a reason and sends a normal reassignment for an unmarked passed deadline', async () => {
    ticketStatus = 'DISPATCHED'
    authenticatedRole = 'ADMIN'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/5' && config.method === 'get') {
        response.data = { ...response.data, response_deadline_at: '2000-01-01T00:00:00Z' }
      }
      return response
    }
    const wrapper = await openTicket()
    expect(wrapper.get('[data-testid="workorder-sla-deadline-passed"]').text()).toBe('响应截止时间已过')
    await wrapper.get('[data-testid="escalation-reassign-btn"]').trigger('click')
    await flushPromises()
    const submit = wrapper.findAll('button').find(button => button.text() === '确认改派')!
    await choose(wrapper, '选择新接单维修员', '维修员 (tech)')
    expect(submit.attributes('disabled')).toBeDefined()
    await wrapper.get('textarea[placeholder="请填写改派或超时升级改派原因"]').setValue('原人员请假')
    await submit.trigger('click')
    await flushPromises()
    await vi.waitFor(() => expect(calls.find(call => call.url === '/tickets/5/reassign')?.body).toEqual({ technician_account_id: 7, scope_authorization_id: 11, reason: '原人员请假', escalate: false }))
    expect(wrapper.text()).toContain('已改派给')
    wrapper.unmount()
  })

  it('resumes a draft with complete AI candidates in the inspection workflow', async () => {
    ticketStatus = 'AI_CANDIDATE_PENDING'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/5' && config.method === 'get') response.data = { ...response.data, evidences: [{ id: 10, evidence_type: 'INSPECTION_PHOTO', analysis_id: 'analysis-1', ai_result_json: { image_width: 100, image_height: 100, image_quality: { quality_grade: 'pass', warnings: [] }, candidates: [{ candidate_id: 'c1', is_fault_candidate: true, candidate_fault_type: 'LAMP_OUT', raw_class: 'lamp_out', fused_confidence: 0.9, bbox_norm: [0.1, 0.2, 0.5, 0.8] }] } }] }
      return response
    }
    const wrapper = await openTicket()
    await wrapper.findAll('button').find(button => button.text() === '逐条处置候选')!.trigger('click')
    await flushPromises()
    const inspection = useInspectionStore(pinia)
    expect(inspection.draftTicket?.id).toBe(5)
    expect(inspection.hasAnalyzed).toBe(true)
    expect(inspection.decisions['10:c1'].decision).toBe('pending')
    expect(wrapper.vm.$router.currentRoute.value.path).toBe('/inspection/new')
    wrapper.unmount()
    inspection.reset()
  })

  it('blocks resuming a draft when an analysis record has no candidate result', async () => {
    ticketStatus = 'AI_CANDIDATE_PENDING'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/5' && config.method === 'get') response.data = { ...response.data, evidences: [{ id: 10, evidence_type: 'INSPECTION_PHOTO', analysis_id: 33, ai_result_json: null }] }
      return response
    }
    const wrapper = await openTicket()
    await wrapper.findAll('button').find(button => button.text() === '逐条处置候选')!.trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="dialog"][aria-label="无法恢复草稿"]').text()).toContain('候选')
    expect(calls.some(call => call.url.endsWith('/confirm'))).toBe(false)
    wrapper.unmount()
  })

  it('saves a candidate draft and refuses to resume it without AI evidence', async () => {
    ticketStatus = 'AI_CANDIDATE_PENDING'
    const wrapper = await openTicket()
    await wrapper.get('input[placeholder="请输入工单标题"]').setValue('已核对路灯')
    await choose(wrapper, '故障类型', '闪烁')
    await wrapper.get('textarea[placeholder="可补充现场位置、灯杆状况等说明"]').setValue('路口光源间歇闪烁')
    const save = wrapper.findAll('button').find(button => button.text() === '保存草稿修改')!
    expect(save.attributes('disabled')).toBeDefined()
    await wrapper.get('textarea[placeholder="请填写人工现场观察依据（必填）"]').setValue('目视确认反复闪烁')
    await save.trigger('click')
    await flushPromises()
    expect(calls.find(call => call.method === 'patch' && call.url === '/tickets/5')?.body).toMatchObject({ title: '已核对路灯', fault_type: 'FLICKERING', description: '路口光源间歇闪烁', manual_note: '目视确认反复闪烁' })
    await wrapper.findAll('button').find(button => button.text() === '逐条处置候选')!.trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="dialog"][aria-label="无法恢复草稿"]').text()).toContain('候选')
    wrapper.unmount()
  })

  it('requires an administrative reason before regrading a ticket', async () => {
    ticketStatus = 'PENDING_DISPATCH'
    authenticatedRole = 'ADMIN'
    const wrapper = await openTicket()
    await wrapper.findAll('button').find(button => button.text() === '手工调级')!.trigger('click')
    const submit = wrapper.findAll('button').find(button => button.text() === '确认调级')!
    expect(submit.attributes('disabled')).toBeDefined()
    await choose(wrapper, '目标优先级', 'P1 特急')
    await wrapper.get('textarea[placeholder="请填写优先级调整理由"]').setValue('现场情况变更')
    expect(submit.attributes('disabled')).toBeUndefined()
    await submit.trigger('click')
    await flushPromises()
    await vi.waitFor(() => expect(calls.find(call => call.url === '/tickets/5/regrade')?.body).toEqual({ priority: 'P1', reason: '现场情况变更' }))
    expect(wrapper.text()).toContain('优先级已调整')
    wrapper.unmount()
  })

  it('requires a reason and confirmation to cancel a pending ticket', async () => {
    ticketStatus = 'PENDING_DISPATCH'
    const wrapper = await openTicket()
    const submit = wrapper.get('[data-testid="workorder-cancel-confirm-btn"]')
    const reason = wrapper.get('[data-testid="workorder-cancel-reason-input"]')
    const focus = vi.spyOn(reason.element as HTMLTextAreaElement, 'focus')
    await wrapper.get('[data-testid="workorder-cancel-btn"]').trigger('click')
    await flushPromises()
    expect(focus).toHaveBeenCalledOnce()
    expect(submit.attributes('disabled')).toBeDefined()
    await reason.setValue('重复报障')
    expect(submit.attributes('disabled')).toBeUndefined()
    await submit.trigger('click')
    await respond('确认撤销误报', '确认撤销')
    await vi.waitFor(() => expect(calls.find(call => call.url.endsWith('/cancel'))?.body).toEqual({ cancel_reason: '重复报障' }))
    expect(wrapper.text()).toContain('工单已撤销')
    expect(wrapper.get('[data-testid="workorder-cancel-btn"]').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('requires an explicit administrative review decision and reason', async () => {
    ticketStatus = 'MANUAL_REVIEW'
    authenticatedRole = 'ADMIN'
    const wrapper = await openTicket()
    const submit = wrapper.get('[data-testid="escalation-resolve-btn"]')
    const radios = wrapper.findAll('input[type="radio"]')
    expect(radios.length).toBeGreaterThan(1)
    for (const radio of radios) {
      expect((radio.element as HTMLInputElement).checked).toBe(false)
      expect(radio.attributes('disabled')).toBeUndefined()
      expect(((radio.element as HTMLInputElement).labels?.[0]?.textContent ?? '').trim()).not.toBe('')
    }
    expect(submit.attributes('disabled')).toBeDefined()
    await wrapper.get('input[value="SPECIAL_CLOSE"]').setValue(true)
    expect((wrapper.get('input[value="SPECIAL_CLOSE"]').element as HTMLInputElement).checked).toBe(true)
    await wrapper.get('[data-testid="escalation-resolve-reason-input"]').setValue('短理由')
    expect(submit.attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('不得少于 10 个字')
    await wrapper.get('[data-testid="escalation-urged-unit-input"]').setValue('维护单位')
    await wrapper.get('input[value="APPROVE_REASSIGN"]').setValue(true)
    expect((wrapper.get('input[value="SPECIAL_CLOSE"]').element as HTMLInputElement).checked).toBe(false)
    expect((wrapper.get('input[value="APPROVE_REASSIGN"]').element as HTMLInputElement).checked).toBe(true)
    expect(wrapper.find('[data-testid="escalation-urged-unit-input"]').exists()).toBe(false)
    expect(submit.attributes('disabled')).toBeUndefined()
    await submit.trigger('click')
    await respond('确认复核裁决', '确认裁决')
    await vi.waitFor(() => expect(calls.find(call => call.url.endsWith('/review-resolve'))?.body).toEqual({ resolution: 'APPROVE_REASSIGN', reason: '短理由' }))
    expect(wrapper.text()).toContain('管理员人工复核裁决已完成')
    wrapper.unmount()
  })

  it('requires a reason for rejection and shows the created rework order', async () => {
    const wrapper = await openTicket()
    expect(wrapper.get('[data-testid="workorder-detail-no"]').text()).toBe('T-5')
    expect(wrapper.get('[data-testid="accept-evidence-compare"]').text()).toContain('暂无巡查证据图')
    await wrapper.get('[data-testid="accept-reject-btn"]').trigger('click')
    const submit = wrapper.get('[data-testid="accept-submit-btn"]')
    expect(submit.attributes('disabled')).toBeDefined()
    await wrapper.get('[data-testid="accept-comment-input"]').setValue('仍然不亮')
    expect(submit.attributes('disabled')).toBeUndefined()
    await submit.trigger('click')
    await flushPromises()
    await vi.waitFor(() => expect(calls.find(call => call.url.endsWith('/acceptance'))?.body).toEqual({ decision: 'REJECTED', comment: '仍然不亮' }))
    expect(wrapper.get('[data-testid="acceptance-rework-created"]').text()).toContain('RW-1')
    wrapper.unmount()
  })

  it('asks for confirmation before approval and blocks writes if refresh fails', async () => {
    rejectRefresh = true
    const wrapper = await openTicket()
    expect(wrapper.find('[data-testid="accept-submit-btn"]').exists()).toBe(true)
    await wrapper.get('[data-testid="accept-pass-btn"]').trigger('click')
    await wrapper.get('[data-testid="accept-submit-btn"]').trigger('click')
    await respond('确认验收通过', '确认通过')
    await vi.waitFor(() => expect(calls.filter(call => call.url.endsWith('/acceptance'))).toHaveLength(1))
    await vi.waitFor(() => expect(calls.find(call => call.url.endsWith('/acceptance'))?.body).toEqual({ decision: 'APPROVED', comment: null }))
    expect(ticketStatus).toBe('CLOSED')
    await vi.waitFor(() => expect(wrapper.text()).toContain('工单详情需要刷新'))
    expect(wrapper.find('[data-testid="accept-submit-btn"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('does not show the inspector acceptance actions to an administrator', async () => {
    authenticatedRole = 'ADMIN'
    const wrapper = await openTicket()
    expect(wrapper.find('[data-testid="accept-submit-btn"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="workorder-detail-no"]').text()).toBe('T-5')
    wrapper.unmount()
  })
})
