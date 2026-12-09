import { webcrypto } from 'node:crypto'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ArcoVue from '@arco-design/web-vue'
import { AxiosError, AxiosHeaders, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import TicketDetailView from '@/views/tickets/TicketDetailView.vue'
import { can } from '@/features/tickets/actions'
import { apiClient } from '@/shared/api'
import { confirmAction } from '@/shared/confirm'
import type { FaultEvidenceOut, ScopeAuthorizationOut, TicketStatus } from '@/shared/types'
import { validateStaticImageFiles } from '@/shared/upload'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'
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

beforeEach(async () => {
  vi.mocked(validateStaticImageFiles).mockReset()
  vi.mocked(confirmAction).mockReset()
  status = 'PENDING_ACCEPTANCE'
  vi.stubGlobal('crypto', webcrypto)
  useErrorBannerStore(pinia).clear()
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  const auth = useAuthStore(pinia)
  auth.clearSession()
  sessionStorage.clear()
  auth.token = 'token'
  apiClient.defaults.adapter = async config => {
    if (config.url === '/auth/me') {
      const scope: ScopeAuthorizationOut = {
        id: 1, account_id: 1, region_id: 1, scope_type: 'INSPECT', is_active: true,
        valid_from: '2000-01-01T00:00:00Z', valid_to: null,
        granted_by_account_id: null, remark: null, created_at: '2000-01-01T00:00:00Z',
      }
      return { data: { account: { id: 1, username: 'inspector', role_code: 'INSPECTOR' }, role_code: 'INSPECTOR', scope_authorizations: [scope] }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    if (config.method === 'get' && config.url === '/tickets/5/operation-fence') {
      return { data: { version: 1, epoch: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', generation: '7' }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    if (config.url === '/health') {
      return { data: { upload_limits: { max_file_bytes: 15728640, max_files: 10, ai_request_timeout_ms: 690000 } }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const id = Number(config.url?.split('/').pop())
    return { data: { id, ticket_no: `T-${id}`, title: `工单 ${id}`, description: '', status, priority: 'P2', fault_type: 'LAMP_OUT', reporter_account_id: 1, lighting_point_id: 2, region_id: 1, rework_count: 0, is_sla_overdue: false, evidences: [], rework_orders: [], repair_processes: [], dispatches: [], acceptances: [], timeline: [], created_at: '2026-01-01T00:00:00Z' }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
  await auth.loadMe()
})

afterEach(() => {
  apiClient.defaults.adapter = originalAdapter
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  useAuthStore(pinia).clearSession()
  sessionStorage.clear()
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

function holdTicketReads() {
  const adapter = apiClient.defaults.adapter
  if (typeof adapter !== 'function') throw new Error('Expected the test HTTP adapter')
  const reads: { ticketId: number; result: ReturnType<typeof deferred<string>> }[] = []
  const attachment = deferred<FaultEvidenceOut[]>()
  const regrade = deferred<AxiosResponse<unknown>>()
  let regradeRequest: InternalAxiosRequestConfig | undefined
  apiClient.defaults.adapter = async config => {
    if (config.method === 'post' && config.url === '/tickets/5/evidences') {
      return { ...await adapter(config), data: await attachment.promise }
    }
    if (config.method === 'post' && config.url === '/tickets/5/regrade') {
      regradeRequest = config
      return regrade.promise
    }
    const match = config.method === 'get' && /^\/tickets\/(5|6)$/.exec(config.url ?? '')
    if (!match) return adapter(config)
    const result = deferred<string>()
    reads.push({ ticketId: Number(match[1]), result })
    const response = await adapter(config)
    const title = await result.promise.catch(() => {
      throw new AxiosError('Readback failed', 'ERR_BAD_RESPONSE', config, undefined, {
        ...response, status: 503, data: { error: { code: 'INTERNAL_ERROR', message: '原工单读回失败' } },
      })
    })
    return { ...response, data: { ...response.data, title } }
  }
  return {
    reads,
    attachment,
    rejectRegrade() {
      const config = regradeRequest
      if (!config) throw new Error('Expected a regrade request')
      const requestId = 'f11-regrade-request'
      regrade.reject(new AxiosError('Conflict', 'ERR_BAD_REQUEST', config, undefined, {
        config, status: 409, statusText: 'Conflict', headers: new AxiosHeaders({ 'x-request-id': requestId }),
        data: { error: {
          code: 'OPERATION_FENCED', message: '操作结果须核对', message_key: 'error.operation_fenced',
          details: { operation_status: 'FENCED_RESULT_UNKNOWN' }, request_id: requestId, timestamp: '2026-01-01T00:00:00Z',
        } },
      }))
    },
  }
}

describe('ticket store write readback', () => {
  it.each(['attachment', 'trusted C2 receipt'] as const)('keeps B browsing when A starts readback after %s', async kind => {
    const http = holdTicketReads()
    const store = useTicketsStore(pinia)
    const { wrapper, router } = await openView()
    try {
      http.reads[0].result.resolve('A initial')
      await flushPromises()
      const write = kind === 'attachment'
        ? store.uploadEvidence(5, [new File(['image'], 'photo.png', { type: 'image/png' })], 'ACCEPTANCE_PHOTO', 'acceptance')
        : store.regrade(5, { priority: 'P1', reason: '核实' })
      const outcome = write.catch((error: unknown) => error)
      await flushPromises()
      await router.push('/tickets/6')
      await flushPromises()
      expect(http.reads.map(({ ticketId }) => ticketId)).toEqual([5, 6])
      if (kind === 'attachment') http.attachment.resolve([{ id: 41 } as FaultEvidenceOut])
      else http.rejectRegrade()
      await flushPromises()
      expect(http.reads.map(({ ticketId }) => ticketId)).toEqual([5, 6, 5])
      expect(store.staleTicketIds).toEqual([5])
      http.reads[2].result.resolve('A readback')
      await outcome
      expect(store.loadingDetail).toBe(true)
      expect(store.staleTicketIds).toEqual([])
      if (kind === 'attachment') {
        expect(store.getUploadedEvidence(5, 'acceptance')).toEqual([41])
        expect(store.getUploadedEvidence(6, 'acceptance')).toEqual([])
      } else {
        expect(store.operationNotices[5]).toBe('FENCED_RESULT_UNKNOWN')
        expect(store.operationNotices[6]).toBeUndefined()
        expect(store.recoverableOperations[5]).toBeUndefined()
      }
      http.reads[1].result.resolve('B current')
      await flushPromises()
      expect(store.detail).toMatchObject({ id: 6, title: 'B current' })
      expect(wrapper.get('[data-testid="workorder-detail-no"]').text()).toBe('T-6')
      expect(wrapper.text()).not.toContain('加载工单详情失败')
      expect(store.loadingDetail).toBe(false)
    } finally {
      wrapper.unmount()
    }
  })

  it('keeps A locked after failed background readback while B has loaded', async () => {
    const http = holdTicketReads()
    const store = useTicketsStore(pinia)
    const first = store.fetchDetail(5)
    http.reads[0].result.resolve('A initial')
    await first
    const write = store.uploadEvidence(5, [new File(['image'], 'photo.png')], 'ACCEPTANCE_PHOTO', 'acceptance')
    const next = store.fetchDetail(6)
    http.reads[1].result.resolve('B current')
    await next
    http.attachment.resolve([{ id: 41 } as FaultEvidenceOut])
    await flushPromises()
    expect(http.reads.map(({ ticketId }) => ticketId)).toEqual([5, 6, 5])
    expect(store.loadingDetail).toBe(false)
    http.reads[2].result.reject(new Error('A readback failed'))
    await write
    expect(store.detail).toMatchObject({ id: 6, title: 'B current' })
    expect(store.staleTicketIds).toEqual([5])
    expect(store.writingTicketIds).toEqual([])
    expect(useErrorBannerStore(pinia).banner).toBeNull()
    await expect(store.uploadEvidence(5, [], 'ACCEPTANCE_PHOTO', 'acceptance')).rejects.toThrow('TICKET_REFRESH_REQUIRED')
    const refreshed = store.fetchDetail(5)
    http.reads[3].result.resolve('A retry')
    await refreshed
    expect(store.staleTicketIds).toEqual([])
  })

  it('shows the API error and retains the lock when readback fails on the current ticket', async () => {
    const http = holdTicketReads()
    const store = useTicketsStore(pinia)
    const first = store.fetchDetail(5)
    http.reads[0].result.resolve('A initial')
    await first
    const write = store.uploadEvidence(5, [new File(['image'], 'photo.png')], 'ACCEPTANCE_PHOTO', 'acceptance')
    http.attachment.resolve([{ id: 41 } as FaultEvidenceOut])
    await flushPromises()
    expect(http.reads.map(({ ticketId }) => ticketId)).toEqual([5, 5])
    http.reads[1].result.reject(new Error('A readback failed'))
    await write
    expect(store.detail).toMatchObject({ id: 5, title: 'A initial' })
    expect(store.staleTicketIds).toEqual([5])
    expect(useErrorBannerStore(pinia).banner?.message).toContain('原工单读回失败')
  })

  it('keeps the newest A after A→B→A while an older A readback is pending', async () => {
    const http = holdTicketReads()
    const store = useTicketsStore(pinia)
    const first = store.fetchDetail(5)
    http.reads[0].result.resolve('A initial')
    await first
    const write = store.uploadEvidence(5, [new File(['image'], 'photo.png')], 'ACCEPTANCE_PHOTO', 'acceptance')
    http.attachment.resolve([{ id: 41 } as FaultEvidenceOut])
    await flushPromises()
    const second = store.fetchDetail(6)
    const next = store.fetchDetail(5)
    const skipped = expect(second).rejects.toThrow('STALE_TICKET_RESPONSE')
    expect(http.reads.map(({ ticketId }) => ticketId)).toEqual([5, 5, 6, 5])
    http.reads[3].result.resolve('A latest')
    await next
    http.reads[1].result.resolve('A old background')
    http.reads[2].result.resolve('B old browsing')
    await Promise.all([skipped, write])
    expect(store.detail).toMatchObject({ id: 5, title: 'A latest' })
    expect(store.staleTicketIds).toEqual([])
  })

  it('uses the write readback when an in-flight return to A predates the write', async () => {
    const http = holdTicketReads()
    const store = useTicketsStore(pinia)
    const first = store.fetchDetail(5)
    http.reads[0].result.resolve('A initial')
    await first
    const write = store.uploadEvidence(5, [new File(['image'], 'photo.png')], 'ACCEPTANCE_PHOTO', 'acceptance')
    const second = store.fetchDetail(6)
    http.reads[1].result.resolve('B current')
    await second
    const next = store.fetchDetail(5)
    http.attachment.resolve([{ id: 41 } as FaultEvidenceOut])
    await flushPromises()
    expect(http.reads.map(({ ticketId }) => ticketId)).toEqual([5, 6, 5, 5])
    http.reads[2].result.resolve('A before write')
    await flushPromises()
    expect(store.detail).toMatchObject({ id: 6, title: 'B current' })
    expect(store.loadingDetail).toBe(true)
    http.reads[3].result.resolve('A after write')
    await expect(next).resolves.toMatchObject({ id: 5, title: 'A after write' })
    await write
    expect(store.detail).toMatchObject({ id: 5, title: 'A after write' })
    expect(store.staleTicketIds).toEqual([])
  })

  it('ignores late A readback after the same account starts a new session on A', async () => {
    const http = holdTicketReads()
    const store = useTicketsStore(pinia)
    const auth = useAuthStore(pinia)
    const first = store.fetchDetail(5)
    http.reads[0].result.resolve('A old session')
    await first
    const write = store.uploadEvidence(5, [new File(['image'], 'photo.png')], 'ACCEPTANCE_PHOTO', 'acceptance')
    http.attachment.resolve([{ id: 41 } as FaultEvidenceOut])
    await flushPromises()
    auth.clearSession()
    auth.token = 'next-token'
    await auth.loadMe()
    const next = store.fetchDetail(5)
    expect(http.reads.map(({ ticketId }) => ticketId)).toEqual([5, 5, 5])
    http.reads[1].result.resolve('A old session readback')
    await write
    expect(store.detail).toBeNull()
    expect(store.loadingDetail).toBe(true)
    expect(store.getUploadedEvidence(5, 'acceptance')).toEqual([])
    http.reads[2].result.resolve('A current session')
    await next
    expect(store.detail).toMatchObject({ id: 5, title: 'A current session' })
    expect(store.staleTicketIds).toEqual([])
  })
})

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

  it('does not upload removed urge evidence before submitting the resolution', async () => {
    status = 'MANUAL_REVIEW'
    useAuthStore(pinia).roleCode = 'ADMIN'
    const selector = '[data-testid="escalation-urge-evidence-input"]'
    const check = deferred<Awaited<ReturnType<typeof validateStaticImageFiles>>>()
    vi.mocked(validateStaticImageFiles).mockResolvedValueOnce({ valid: true }).mockReturnValueOnce(check.promise)
    vi.mocked(confirmAction).mockResolvedValueOnce(true)
    const upload = vi.spyOn(useTicketsStore(pinia), 'uploadEvidence')
    const review = vi.spyOn(useTicketsStore(pinia), 'reviewResolve')
    const { wrapper } = await openView()
    await wrapper.get('input[value="SPECIAL_CLOSE"]').setValue(true)
    await wrapper.get('[data-testid="escalation-resolve-reason-input"]').setValue('已多次督促并核实处理结果')
    await wrapper.get('[data-testid="escalation-urged-at-input"]').setValue('2026-01-02T10:30')
    await wrapper.get('[data-testid="escalation-urged-unit-input"]').setValue('维护单位')
    await selectFile(wrapper, selector, 'removed.png')
    await flushPromises()
    await selectFile(wrapper, selector, 'second.png')
    await flushPromises()
    expect(validateStaticImageFiles).toHaveBeenCalledTimes(2)
    await wrapper.get('.review-resolve-panel .pending-file-item button').trigger('click')
    check.resolve({ valid: true })
    await flushPromises()
    expect(upload).not.toHaveBeenCalled()
    expect(review).not.toHaveBeenCalled()
    expect(wrapper.text()).not.toContain('removed.png')
    wrapper.unmount()
  })

  it('locks urge evidence removal during submission validation and submits the original snapshot', async () => {
    status = 'MANUAL_REVIEW'
    useAuthStore(pinia).roleCode = 'ADMIN'
    const check = deferred<Awaited<ReturnType<typeof validateStaticImageFiles>>>()
    vi.mocked(validateStaticImageFiles).mockResolvedValueOnce({ valid: true }).mockReturnValueOnce(check.promise)
    vi.mocked(confirmAction).mockResolvedValueOnce(true)
    const store = useTicketsStore(pinia)
    const upload = vi.spyOn(store, 'uploadEvidence').mockResolvedValueOnce([{ id: 42 } as FaultEvidenceOut])
    const review = vi.spyOn(store, 'reviewResolve').mockRejectedValueOnce(new Error('test stop'))
    const { wrapper } = await openView()
    await wrapper.get('input[value="SPECIAL_CLOSE"]').setValue(true)
    await wrapper.get('[data-testid="escalation-resolve-reason-input"]').setValue('已多次督促并核实处理结果')
    await wrapper.get('[data-testid="escalation-urged-at-input"]').setValue('2026-01-02T10:30')
    await wrapper.get('[data-testid="escalation-urged-unit-input"]').setValue('维护单位')
    await selectFile(wrapper, '[data-testid="escalation-urge-evidence-input"]', 'snapshot.png')
    await flushPromises()
    await wrapper.get('[data-testid="escalation-resolve-btn"]').trigger('click')
    await flushPromises()
    expect(validateStaticImageFiles).toHaveBeenCalledTimes(2)
    const remove = wrapper.get('.review-resolve-panel .pending-file-item button')
    expect((remove.element as HTMLButtonElement).disabled).toBe(true)
    await remove.trigger('click')
    expect(wrapper.text()).toContain('snapshot.png')
    expect(upload).not.toHaveBeenCalled()
    expect(review).not.toHaveBeenCalled()
    check.resolve({ valid: true })
    await flushPromises()
    expect(upload).toHaveBeenCalledTimes(1)
    const [ticketId, files, evidenceType, purpose] = upload.mock.calls[0]
    expect(ticketId).toBe(5)
    expect(files.map(file => file.name)).toEqual(['snapshot.png'])
    expect(evidenceType).toBe('ACCEPTANCE_PHOTO')
    expect(purpose).toBe('urge')
    expect(review).toHaveBeenCalledTimes(1)
    expect(review.mock.calls[0][0]).toBe(5)
    expect(review.mock.calls[0][1]).toEqual({
      resolution: 'SPECIAL_CLOSE', reason: '已多次督促并核实处理结果',
      urged_at: new Date('2026-01-02T10:30').toISOString(), urged_unit: '维护单位', urge_evidence_ids: [42],
    })
    wrapper.unmount()
  })

  it('uploads only the acceptance files selected at click time and preserves the next selection', async () => {
    const check = deferred<Awaited<ReturnType<typeof validateStaticImageFiles>>>()
    vi.mocked(validateStaticImageFiles).mockResolvedValueOnce({ valid: true }).mockReturnValueOnce(check.promise).mockResolvedValueOnce({ valid: true })
    const upload = vi.spyOn(useTicketsStore(pinia), 'uploadEvidence').mockResolvedValueOnce([{ id: 42 } as FaultEvidenceOut])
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
    expect(upload).toHaveBeenCalledTimes(1)
    const [ticketId, files, type, purpose] = upload.mock.calls[0]
    expect([ticketId, files.map(file => file.name), type, purpose]).toEqual([5, ['first.png'], 'ACCEPTANCE_PHOTO', 'acceptance'])
    expect(wrapper.text()).not.toContain('first.png')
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
        response.data = {
          ...response.data,
          response_deadline_at: '2000-01-01T00:00:00Z',
          repair_deadline_at: state === 'PENDING_ACCEPTANCE' ? '2001-06-15T12:00:00Z' : '2999-01-01T00:00:00Z',
        }
      }
      return response
    }
    const { wrapper } = await openView()
    expect(wrapper.find('[data-testid="workorder-sla-overdue-badge"]').exists()).toBe(false)
    const reminder = wrapper.find('[data-testid="workorder-sla-deadline-passed"]')
    if (stage) expect(reminder.text()).toBe('响应截止时间已过')
    else expect(reminder.exists()).toBe(false)
    if (state === 'PENDING_ACCEPTANCE') {
      const repairDeadline = wrapper.get('[data-testid="workorder-detail-repair-deadline"]')
      expect(repairDeadline.text()).toContain('2001')
      expect(repairDeadline.text()).not.toContain('超时')
      expect(repairDeadline.attributes('data-overdue')).toBe('false')
      expect(repairDeadline.classes()).not.toContain('is-overdue-text')
      expect(repairDeadline.find('.is-overdue-text').exists()).toBe(false)
    }
    wrapper.unmount()
  })

  it('locks the dispatch payload after an unknown outcome and retries with the original key', async () => {
    status = 'PENDING_DISPATCH'
    const auth = useAuthStore(pinia)
    auth.roleCode = 'ADMIN'
    auth.scopeAuthorizations = auth.scopeAuthorizations.map(scope => ({ ...scope, scope_type: 'MANAGE' }))
    const adapter = apiClient.defaults.adapter
    if (typeof adapter !== 'function') throw new Error('expected test adapter')
    const requests: Array<{ key: string; body: unknown }> = []
    apiClient.defaults.adapter = async config => {
      if (config.url === '/tickets/5/dispatch' && config.method === 'post') {
        requests.push({ key: String(config.headers.get('Idempotency-Key')), body: JSON.parse(String(config.data)) })
        throw new Error('响应丢失')
      }
      if (config.url?.endsWith('/dispatch-candidates')) {
        return { data: { candidates: [
          { account_id: 7, username: 'one', full_name: '维修员甲', scope_authorization_id: 11, active_dispatch_count: 0, max_active_dispatch: 5, recommend_score: 0.9 },
          { account_id: 8, username: 'two', full_name: '维修员乙', scope_authorization_id: 12, active_dispatch_count: 0, max_active_dispatch: 5, recommend_score: 0.8 },
        ], excluded: [] }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
      }
      return adapter(config)
    }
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
    await vi.waitFor(() => {
      expect(requests).toHaveLength(1)
      expect(useTicketsStore(pinia).ticketIntents[5]?.phase).toBe('unknown')
    })
    await flushPromises()
    expect(requests[0].key).toMatch(/^[a-f0-9]{64}$/)
    expect(requests[0].body).toEqual({ technician_account_id: 7, scope_authorization_id: 11, dispatch_mode: 'MANUAL', remark: null })
    const dialog = wrapper.get('[role="dialog"][aria-label="指派区域授权维修员"]')
    const select = dialog.get('.arco-select')
    expect(select.classes()).toContain('arco-select-view-disabled')
    expect((select.get('input').element as HTMLInputElement).disabled).toBe(true)
    expect((dialog.get('textarea[placeholder="可填写现场注意事项"]').element as HTMLTextAreaElement).disabled).toBe(true)
    expect((submit.element as HTMLButtonElement).disabled).toBe(true)
    await submit.trigger('click')
    expect(requests).toHaveLength(1)
    await dialog.findAll('button').find(button => button.text() === '原样重试')!.trigger('click')
    await vi.waitFor(() => {
      expect(requests).toHaveLength(2)
      expect(useTicketsStore(pinia).ticketIntents[5]?.phase).toBe('unknown')
    })
    expect(requests[1]).toEqual(requests[0])
    wrapper.unmount()
  })

  it('releases a dispatch intent after a trusted business rejection', async () => {
    status = 'PENDING_DISPATCH'
    useAuthStore(pinia).roleCode = 'ADMIN'
    const adapter = apiClient.defaults.adapter
    if (typeof adapter !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      if (config.url === '/tickets/5/dispatch' && config.method === 'post') {
        const response = {
          data: { error: { code: 'DISPATCH_TECHNICIAN_NOT_ELIGIBLE', message: '维修员不符合条件', message_key: 'dispatch.not_eligible', details: null, request_id: 'req-1', timestamp: '2026-01-01T00:00:00Z' } },
          status: 422, statusText: 'Unprocessable Entity', headers: new AxiosHeaders({ 'x-request-id': 'req-1' }), config,
        }
        throw new AxiosError('rejected', undefined, config, undefined, response)
      }
      return adapter(config)
    }
    const store = useTicketsStore(pinia)
    await expect(store.dispatch(5, { technician_account_id: 7, scope_authorization_id: 11, dispatch_mode: 'MANUAL', remark: null })).rejects.toMatchObject({ httpStatus: 422, standardResponse: true, error: { code: 'DISPATCH_TECHNICIAN_NOT_ELIGIBLE' } })
    expect(store.ticketIntents[5]).toBeUndefined()
    expect(store.recoverableOperations[5]).toBeUndefined()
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
    const ownPendingDispatch = { ...ticket, reporter_account_id: 1, status: 'PENDING_DISPATCH' as const }
    expect(can('cancel', ownPendingDispatch, user)).toBe(true)
    expect(can('cancel', ownPendingDispatch, { ...user, scope_authorizations: [] })).toBe(false)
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
