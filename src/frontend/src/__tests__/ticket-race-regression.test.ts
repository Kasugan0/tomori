import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ArcoVue from '@arco-design/web-vue'
import { AxiosHeaders } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import TicketDetailView from '@/views/tickets/TicketDetailView.vue'
import { can } from '@/features/tickets/actions'
import { apiClient } from '@/shared/api'
import { confirmAction } from '@/shared/confirm'
import type { ScopeAuthorizationOut, TicketStatus } from '@/shared/types'
import { validateStaticImageFiles } from '@/shared/upload'
import { useAuthStore } from '@/stores/auth'
import { pinia } from '@/stores/pinia'
import { useTicketsStore } from '@/stores/tickets'

vi.mock('@/shared/confirm', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/shared/confirm')>(),
  confirmAction: vi.fn(),
}))

vi.mock('@/shared/upload', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/shared/upload')>(),
  validateStaticImageFiles: vi.fn(),
}))

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: unknown) => void
  const promise = new Promise<T>((done, fail) => { resolve = done; reject = fail })
  return { promise, resolve, reject }
}

const originalAdapter = apiClient.defaults.adapter
let status: TicketStatus

beforeEach(() => {
  vi.mocked(validateStaticImageFiles).mockReset()
  vi.mocked(confirmAction).mockReset()
  status = 'PENDING_ACCEPTANCE'
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  const auth = useAuthStore(pinia)
  auth.clearSession()
  auth.token = 'token'
  auth.roleCode = 'INSPECTOR'
  auth.account = { id: 1, username: 'inspector', role_code: 'INSPECTOR' } as NonNullable<typeof auth.account>
  apiClient.defaults.adapter = async config => {
    if (config.url === '/health') {
      return { data: { upload_limits: { max_file_bytes: 15728640, max_files: 10, ai_request_timeout_ms: 690000 } }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const id = Number(config.url?.split('/').pop())
    return { data: { id, ticket_no: `T-${id}`, title: `工单 ${id}`, description: '', status, priority: 'P2', fault_type: 'LAMP_OUT', reporter_account_id: 1, lighting_point_id: 2, region_id: 1, rework_count: 0, is_sla_overdue: false, evidences: [], rework_orders: [], repair_processes: [], dispatches: [], acceptances: [], timeline: [], created_at: '2026-01-01T00:00:00Z' }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
})

afterEach(() => {
  apiClient.defaults.adapter = originalAdapter
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  useAuthStore(pinia).clearSession()
})

async function openView() {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/tickets/:ticketId', component: TicketDetailView },
    { path: '/tickets', component: { template: '<div />' } },
  ] })
  await router.push('/tickets/5')
  await router.isReady()
  const wrapper = mount(TicketDetailView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue] } })
  await flushPromises()
  return { wrapper, router }
}

function selectFile(wrapper: ReturnType<typeof mount>, selector: string, name: string) {
  const input = wrapper.get(selector)
  Object.defineProperty(input.element, 'files', { configurable: true, value: [new File(['image'], name, { type: 'image/png' })] })
  return input.trigger('change')
}

describe('ticket detail asynchronous context', () => {
  it.each([
    ['acceptance', 'PENDING_ACCEPTANCE', 'INSPECTOR', '.acceptance-action-panel input[type="file"]', true],
    ['acceptance', 'PENDING_ACCEPTANCE', 'INSPECTOR', '.acceptance-action-panel input[type="file"]', false],
    ['urge', 'MANUAL_REVIEW', 'ADMIN', '[data-testid="escalation-urge-evidence-input"]', true],
    ['urge', 'MANUAL_REVIEW', 'ADMIN', '[data-testid="escalation-urge-evidence-input"]', false],
  ] as const)('ignores old %s validation after navigating to another ticket', async (_kind, state, role, selector, oldValid) => {
    status = state
    useAuthStore(pinia).roleCode = role
    const oldCheck = deferred<Awaited<ReturnType<typeof validateStaticImageFiles>>>()
    const newCheck = deferred<Awaited<ReturnType<typeof validateStaticImageFiles>>>()
    vi.mocked(validateStaticImageFiles).mockReturnValueOnce(oldCheck.promise).mockReturnValueOnce(newCheck.promise)
    const { wrapper, router } = await openView()
    if (role === 'ADMIN') await wrapper.get('input[value="SPECIAL_CLOSE"]').setValue(true)
    await selectFile(wrapper, selector, 'old.png')
    await router.push('/tickets/6')
    await flushPromises()
    if (role === 'ADMIN') await wrapper.get('input[value="SPECIAL_CLOSE"]').setValue(true)
    await selectFile(wrapper, selector, 'new.png')
    newCheck.resolve({ valid: true })
    await flushPromises()
    oldCheck.resolve(oldValid ? { valid: true } : { valid: false, code: 'UNSUPPORTED_IMAGE_FORMAT', message: '旧工单校验错误' })
    await flushPromises()
    expect(wrapper.get('[data-testid="workorder-detail-no"]').text()).toBe('T-6')
    expect(wrapper.text()).toContain('new.png')
    expect(wrapper.text()).not.toContain('old.png')
    expect(wrapper.text()).not.toContain('旧工单校验错误')
    wrapper.unmount()
  })

  it.each([
    ['acceptance', 'PENDING_ACCEPTANCE', 'INSPECTOR', '.acceptance-action-panel input[type="file"]', '.acceptance-action-panel .pending-file-item button'],
    ['urge', 'MANUAL_REVIEW', 'ADMIN', '[data-testid="escalation-urge-evidence-input"]', '.review-resolve-panel .pending-file-item button'],
  ] as const)('does not upload removed %s evidence when upload validation is pending', async (kind, state, role, selector, removeSelector) => {
    status = state
    useAuthStore(pinia).roleCode = role
    const check = deferred<Awaited<ReturnType<typeof validateStaticImageFiles>>>()
    vi.mocked(validateStaticImageFiles).mockResolvedValueOnce({ valid: true }).mockReturnValueOnce(check.promise)
    vi.mocked(confirmAction).mockResolvedValueOnce(true)
    const upload = vi.spyOn(useTicketsStore(pinia), 'uploadEvidence')
    const review = vi.spyOn(useTicketsStore(pinia), 'reviewResolve')
    const { wrapper } = await openView()
    if (kind === 'urge') {
      await wrapper.get('input[value="SPECIAL_CLOSE"]').setValue(true)
      await wrapper.get('[data-testid="escalation-resolve-reason-input"]').setValue('已多次督促并核实处理结果')
      await wrapper.get('[data-testid="escalation-urged-at-input"]').setValue('2026-01-02T10:30')
      await wrapper.get('[data-testid="escalation-urged-unit-input"]').setValue('维护单位')
    }
    await selectFile(wrapper, selector, 'removed.png')
    await flushPromises()
    if (kind === 'urge') await wrapper.get('[data-testid="escalation-resolve-btn"]').trigger('click')
    else await wrapper.findAll('button').find(button => button.text() === '立即上传 (1 张)')!.trigger('click')
    await flushPromises()
    expect(validateStaticImageFiles).toHaveBeenCalledTimes(2)
    await wrapper.get(removeSelector).trigger('click')
    check.resolve({ valid: true })
    await flushPromises()
    expect(upload).not.toHaveBeenCalled()
    expect(review).not.toHaveBeenCalled()
    expect(wrapper.text()).not.toContain('removed.png')
    wrapper.unmount()
  })

  it('does not upload an outdated acceptance snapshot after another file is selected', async () => {
    const check = deferred<Awaited<ReturnType<typeof validateStaticImageFiles>>>()
    vi.mocked(validateStaticImageFiles).mockResolvedValueOnce({ valid: true }).mockReturnValueOnce(check.promise).mockResolvedValueOnce({ valid: true })
    const upload = vi.spyOn(useTicketsStore(pinia), 'uploadEvidence')
    const { wrapper } = await openView()
    const selector = '.acceptance-action-panel input[type="file"]'
    await selectFile(wrapper, selector, 'first.png')
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '立即上传 (1 张)')!.trigger('click')
    await flushPromises()
    await selectFile(wrapper, selector, 'second.png')
    await flushPromises()
    check.resolve({ valid: true })
    await flushPromises()
    expect(upload).not.toHaveBeenCalled()
    expect(wrapper.text()).toContain('first.png')
    expect(wrapper.text()).toContain('second.png')
    wrapper.unmount()
  })

  it('does not replace the new ticket load error with an older failure', async () => {
    const oldRequest = deferred<Awaited<ReturnType<ReturnType<typeof useTicketsStore>['fetchDetail']>>>()
    const newRequest = deferred<Awaited<ReturnType<ReturnType<typeof useTicketsStore>['fetchDetail']>>>()
    vi.spyOn(useTicketsStore(pinia), 'fetchDetail').mockReturnValueOnce(oldRequest.promise).mockReturnValueOnce(newRequest.promise)
    const { wrapper, router } = await openView()
    await router.push('/tickets/6')
    await flushPromises()
    newRequest.reject({ httpStatus: 500, error: { code: 'SERVER_ERROR', message: '新工单加载失败' } })
    await flushPromises()
    expect(wrapper.text()).toContain('新工单加载失败')
    oldRequest.reject({ httpStatus: 500, error: { code: 'SERVER_ERROR', message: '旧工单加载失败' } })
    await flushPromises()
    expect(wrapper.text()).toContain('新工单加载失败')
    expect(wrapper.text()).not.toContain('旧工单加载失败')
    wrapper.unmount()
  })
})

describe('ticket SLA and dispatch retries', () => {
  it.each([
    ['PENDING_DISPATCH', 'RESPONSE'],
    ['IN_REPAIR', null],
    ['PENDING_ACCEPTANCE', null],
  ] as const)('handles an elapsed response deadline in %s', async (state, stage) => {
    status = state
    const adapter = apiClient.defaults.adapter
    if (typeof adapter !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await adapter(config)
      if (config.url === '/tickets/5') {
        response.data = { ...response.data, response_deadline_at: '2000-01-01T00:00:00Z', repair_deadline_at: '2999-01-01T00:00:00Z' }
      }
      return response
    }
    const { wrapper } = await openView()
    const badge = wrapper.find('[data-testid="workorder-sla-overdue-badge"]')
    if (stage) expect(badge.attributes('data-overdue-stage')).toBe(stage)
    else expect(badge.exists()).toBe(false)
    wrapper.unmount()
  })

  it.each(['remark', 'candidate'] as const)('reuses the dispatch key on retry and changes it after editing %s', async field => {
    status = 'PENDING_DISPATCH'
    useAuthStore(pinia).roleCode = 'ADMIN'
    const adapter = apiClient.defaults.adapter
    if (typeof adapter !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      if (config.url?.endsWith('/dispatch-candidates')) {
        return { data: { candidates: [
          { account_id: 7, username: 'one', full_name: '维修员甲', scope_authorization_id: 11, active_dispatch_count: 0, max_active_dispatch: 5, recommend_score: 0.9 },
          { account_id: 8, username: 'two', full_name: '维修员乙', scope_authorization_id: 12, active_dispatch_count: 0, max_active_dispatch: 5, recommend_score: 0.8 },
        ], excluded: [] }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
      }
      return adapter(config)
    }
    const dispatch = vi.spyOn(useTicketsStore(pinia), 'dispatch').mockRejectedValue(new Error('派工失败'))
    const { wrapper } = await openView()
    await wrapper.findAll('button').find(button => button.text() === '立即派工')!.trigger('click')
    await flushPromises()
    const choose = async (name: string) => {
      await wrapper.get('[role="dialog"][aria-label="指派区域授权维修员"] .arco-select').trigger('click')
      await flushPromises()
      const option = Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option')).find(item => item.textContent?.includes(name) && !item.closest('[style*="display: none"]'))
      expect(option).toBeDefined()
      option!.click()
      await flushPromises()
    }
    await choose('维修员甲')
    const submit = wrapper.findAll('button').find(button => button.text() === '确认派工')!
    await submit.trigger('click')
    await flushPromises()
    await submit.trigger('click')
    await flushPromises()
    expect(dispatch).toHaveBeenCalledTimes(2)
    const firstKey = dispatch.mock.calls[0][2]
    expect(firstKey).toBeTruthy()
    expect(dispatch.mock.calls[1][2]).toBe(firstKey)
    if (field === 'remark') await wrapper.get('textarea[placeholder="可填写现场注意事项"]').setValue('现场断电')
    else await choose('维修员乙')
    await submit.trigger('click')
    await flushPromises()
    expect(dispatch).toHaveBeenCalledTimes(3)
    expect(dispatch.mock.calls[2][2]).not.toBe(firstKey)
    expect(dispatch.mock.calls[2][1]).toMatchObject(field === 'remark' ? { remark: '现场断电' } : { technician_account_id: 8, scope_authorization_id: 12 })
    wrapper.unmount()
  })
})

describe('ticket action authorization', () => {
  const scope: ScopeAuthorizationOut = { id: 1, account_id: 1, region_id: 7, scope_type: 'INSPECT', is_active: true, valid_from: '2000-01-01T00:00:00Z', valid_to: '2999-01-01T00:00:00Z', granted_by_account_id: null, remark: null, created_at: '2000-01-01T00:00:00Z' }
  const ticket = { status: 'AI_CANDIDATE_PENDING' as const, reporter_account_id: 2, region_id: 7 }
  const user = { id: 1, role_code: 'INSPECTOR' as const, scope_authorizations: [scope] }

  it('allows another inspector’s draft only with an active, current authorization for its region', () => {
    expect(can('cancel', ticket, user)).toBe(true)
    expect(can('cancel', ticket, { ...user, scope_authorizations: [{ ...scope, valid_to: '2001-01-01T00:00:00Z' }] })).toBe(false)
    expect(can('cancel', ticket, { ...user, scope_authorizations: [{ ...scope, valid_from: '2999-01-01T00:00:00Z', valid_to: null }] })).toBe(false)
    expect(can('cancel', ticket, { ...user, scope_authorizations: [{ ...scope, region_id: 8 }] })).toBe(false)
    expect(can('cancel', ticket, { ...user, scope_authorizations: [{ ...scope, is_active: false }] })).toBe(false)
    expect(can('cancel', ticket, { ...user, scope_authorizations: [{ ...scope, account_id: 2 }] })).toBe(false)
    expect(can('cancel', { ...ticket, status: 'PENDING_DISPATCH' }, user)).toBe(false)
    expect(can('cancel', { ...ticket, reporter_account_id: 1, status: 'PENDING_DISPATCH' }, { ...user, scope_authorizations: [] })).toBe(true)
  })

  it.each([
    ['AI_CANDIDATE_PENDING', false], ['PENDING_DISPATCH', true], ['DISPATCHED', true],
    ['IN_REPAIR', true], ['REWORK_PENDING_DISPATCH', true], ['PENDING_ACCEPTANCE', true],
    ['MANUAL_REVIEW', true], ['CLOSED', false], ['CANCELLED', false],
  ] as Array<[TicketStatus, boolean]>)('gates administrator regrade in %s', (state, allowed) => {
    expect(can('regrade', { ...ticket, status: state }, { id: 1, role_code: 'ADMIN' })).toBe(allowed)
    expect(can('regrade', { ...ticket, status: state }, user)).toBe(false)
  })
})
