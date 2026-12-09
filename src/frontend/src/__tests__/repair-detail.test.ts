import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ArcoVue from '@arco-design/web-vue'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { setConfirmContext } from '@/shared/confirm'
import { useAuthStore } from '@/stores/auth'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { createMemoryHistory, createRouter } from 'vue-router'
import RepairDetailView from '@/views/repair/RepairDetailView.vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import { apiClient } from '@/shared/api'
import { ERROR_CODE_TEXT } from '@/shared/enums'
import { pinia } from '@/stores/pinia'
import { useDispatchesStore } from '@/stores/dispatches'
import type { DispatchRecordOut, TicketStatus } from '@/shared/types'

const technicianId = 7
const originalAdapter = apiClient.defaults.adapter
const safetyIds = ['power-isolated', 'voltage-verified-zero', 'insulation-intact', 'grounding-connected', 'ppe-worn']
let status: DispatchRecordOut['status'] = 'ACCEPTED'
let rejectionTicketStatus: TicketStatus | undefined
let calls: Array<{ method: string | undefined, url: string | undefined, data: unknown }>

const completedProcess = {
  id: 11, dispatch_record_id: 3, ticket_id: 5, technician_account_id: technicianId,
  arrived_at: '2026-01-01T00:00:00Z', electrical_safety_checked: true,
  safety_note: '断电验电', root_cause: '驱动故障', repair_summary: '更换驱动',
}

enableAutoUnmount(afterEach)
beforeEach(() => {
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
  calls = []
  status = 'ACCEPTED'
  rejectionTicketStatus = 'PENDING_DISPATCH'
  const technician = useAuthStore(pinia)
  technician.account = {
    id: technicianId, username: 'technician', full_name: '维修员', employee_no: null,
    phone: null, email: null, status: 'ACTIVE', role_code: 'TECHNICIAN', skills: [],
    max_active_dispatch: 5, token_version: 0, manager_account_id: null,
    last_login_at: null, created_at: '2026-01-01T00:00:00Z',
  }
  useDispatchesStore(pinia).myDispatches = []
  apiClient.defaults.adapter = async config => {
    const url = config.url ?? ''
    const data = typeof config.data === 'string' ? JSON.parse(config.data) : config.data
    calls.push({ method: config.method, url, data })
    if (config.method === 'get' && (url === '/dispatches/999' || url === '/dispatches/4')) {
      const response: AxiosResponse = { data: { error: { code: 'RESOURCE_NOT_FOUND', message: '派工记录不存在' } }, status: 404, statusText: 'Not Found', headers: new AxiosHeaders(), config }
      throw new AxiosError('not found', 'ERR_BAD_REQUEST', config, undefined, response)
    }
    if (url.endsWith('/reject')) status = 'REJECTED'
    if (url.endsWith('/accept')) status = 'ACCEPTED'
    if (url.endsWith('/complete')) status = 'COMPLETED'
    if (url.endsWith('/escalate')) status = 'ESCALATED'
    const dispatch = { id: 3, ticket_id: 5, technician_account_id: technicianId, status, ticket_status: status === 'REJECTED' ? rejectionTicketStatus : undefined, region_id: 1, ticket_no: 'T-5', accept_deadline_at: '2099-01-01T00:00:00Z', repair_deadline_at: '2099-01-01T00:00:00Z', dispatched_at: '2026-01-01T00:00:00Z' }
    let response: unknown = dispatch
    if (url === '/health') response = { upload_limits: { max_files: 10, max_file_bytes: 15 * 1024 * 1024, ai_request_timeout_ms: 30000 } }
    if (url === '/dispatches') response = { items: [dispatch], total: 1, page: 1, page_size: 100 }
    if (url === '/tickets/5') {
      response = {
        id: 5, ticket_no: 'T-5', evidences: [], dispatches: [dispatch],
        repair_processes: status === 'COMPLETED' ? [completedProcess] : [],
        status: status === 'COMPLETED' ? 'PENDING_ACCEPTANCE' : dispatch.ticket_status ?? 'IN_REPAIR',
      }
    }
    if (url.endsWith('/complete')) response = { dispatch, ticket: { id: 5, status: 'PENDING_ACCEPTANCE' }, repair_process_id: 1, material_usage_ids: [] }
    return { data: response, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
})
afterEach(() => { useAuthStore(pinia).clearSession(); apiClient.defaults.adapter = originalAdapter; useDispatchesStore(pinia).myDispatches = []; vi.restoreAllMocks(); vi.unstubAllGlobals() })

async function openDetail(id = '3') {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/repairs/:dispatchId', component: RepairDetailView },
    { path: '/repairs', component: { template: '<div />' } },
  ] })
  await router.push(`/repairs/${id}`)
  await router.isReady()
  const wrapper = mount(RepairDetailView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
  setConfirmContext(wrapper.vm.$.appContext)
  await flushPromises()
  expect(calls.filter(call => call.url === '/repair-processes' || call.url === '/dispatches')).toHaveLength(0)
  return wrapper
}

async function checkAll(wrapper: ReturnType<typeof mount>) {
  await wrapper.get('[data-testid="repair-arrival-checkin-btn"]').trigger('click')
  await wrapper.get('[data-testid="repair-safety-checkbox"] input').setValue(true)
  for (const id of safetyIds) await wrapper.get(`[data-testid="repair-safety-item-${id}"] input`).setValue(true)
  await wrapper.get('[data-testid="repair-safety-note-input"]').setValue('断电验电完成')
  await wrapper.get('[data-testid="repair-process-note-input"]').setValue('更换驱动')
}

async function respond(text: '确认拒单' | '取消') {
  const findDialog = () => document.querySelector('[role="dialog"][aria-label="确认拒单"]')
  await vi.waitFor(() => expect(findDialog()?.contains(document.activeElement)).toBe(true))
  const dialog = findDialog()!
  const button = Array.from(dialog.querySelectorAll('button')).find(item => item.textContent?.trim() === text)
  expect(button).toBeDefined()
  button!.click()
  await vi.waitFor(() => expect(dialog.isConnected).toBe(false))
  await flushPromises()
}

describe('repair detail workflow', () => {
  it('keeps escalation open and blocks duplicate submission while its request is pending', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let rejectEscalation!: (error: Error) => void
    apiClient.defaults.adapter = config => {
      if (!config.url?.endsWith('/escalate')) return next(config)
      calls.push({ method: config.method, url: config.url, data: config.data })
      return new Promise((_resolve, reject) => { rejectEscalation = reject })
    }
    const wrapper = await openDetail()
    await wrapper.get('[data-testid="repair-escalate-btn"]').trigger('click')
    const dialog = wrapper.get('[role="dialog"][aria-label="异常升级（转管理员人工复核）"]')
    const modal = wrapper.findComponent(AccessibleModal)
    const reason = dialog.get('textarea')
    await reason.setValue('需要封路')
    const submit = dialog.findAll('button').find(button => button.text() === '确认异常升级')!
    await submit.trigger('click')
    expect(submit.attributes('disabled')).toBeDefined()
    document.documentElement.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await flushPromises()
    expect(modal.props('visible')).toBe(true)
    expect(modal.emitted('update:visible') ?? []).not.toContainEqual([false])
    const backdrop = dialog.get('.arco-modal-wrapper')
    await backdrop.trigger('mousedown')
    await backdrop.trigger('click')
    await flushPromises()
    expect(modal.props('visible')).toBe(true)
    expect(modal.emitted('update:visible') ?? []).not.toContainEqual([false])
    expect(modal.emitted('close') ?? []).toHaveLength(0)
    await submit.trigger('click')
    expect(calls.filter(call => call.url?.endsWith('/escalate'))).toHaveLength(1)
    rejectEscalation(new Error('升级失败'))
    await flushPromises()
    expect(modal.props('visible')).toBe(true)
    expect((reason.element as HTMLTextAreaElement).value).toBe('需要封路')
    wrapper.unmount()
  })

  it.each([false, true])('shows the ticket identity when dispatch has no ticket number (detail fails=%s)', async detailFails => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      if (config.url === '/tickets/5' && detailFails) {
        const response: AxiosResponse = { data: { error: { code: 'SERVICE_UNAVAILABLE', message: '工单详情暂不可用' } }, status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(), config }
        throw new AxiosError('unavailable', undefined, config, undefined, response)
      }
      const response = await next(config)
      if (config.url === '/dispatches/3') response.data = { ...response.data, ticket_no: undefined }
      return response
    }
    const wrapper = await openDetail()
    expect(wrapper.text()).toContain(detailFails ? '工单 #5' : 'T-5')
    if (detailFails) {
      expect(useErrorBannerStore(pinia).banner?.code).toBe('SERVICE_UNAVAILABLE')
      expect(wrapper.find('[data-testid="repair-arrival-checkin-btn"]').exists()).toBe(false)
    }
    expect(calls.some(call => call.method !== 'get')).toBe(false)
    wrapper.unmount()
  })

  it('displays an incomplete electrical safety record as incomplete', async () => {
    status = 'COMPLETED'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/5') response.data.repair_processes = [{ ...completedProcess, electrical_safety_checked: false, safety_note: null }]
      return response
    }
    const wrapper = await openDetail()
    expect(wrapper.text()).toContain('本次完工记录（#11）')
    expect(wrapper.text()).toContain('未完成')
    expect(wrapper.text()).not.toContain('全部 6 件套已确认')
    expect(calls.some(call => call.method !== 'get')).toBe(false)
    wrapper.unmount()
  })

  it('retains the repair form and does not complete when automatic photo upload fails', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let uploadAttempts = 0
    apiClient.defaults.adapter = async config => {
      if (config.url === '/tickets/5/evidences' && config.method === 'post') {
        uploadAttempts++
        const response: AxiosResponse = { data: { error: { code: 'SERVICE_UNAVAILABLE', message: '照片上传失败' } }, status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(), config }
        throw new AxiosError('unavailable', undefined, config, undefined, response)
      }
      return next(config)
    }
    const wrapper = await openDetail()
    await checkAll(wrapper)
    const input = wrapper.get('input[type="file"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'repair.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('[data-testid="repair-complete-submit-btn"]').trigger('click')
    await flushPromises()
    expect(uploadAttempts).toBe(1)
    expect(calls.some(call => call.url === '/dispatches/3/complete')).toBe(false)
    expect(useErrorBannerStore(pinia).banner?.code).toBe('SERVICE_UNAVAILABLE')
    expect((wrapper.get('[data-testid="repair-process-note-input"]').element as HTMLTextAreaElement).value).toBe('更换驱动')
    expect(wrapper.text()).toContain('repair.png')
    wrapper.unmount()
  })

  it('uploads selected repair evidence before submitting completion', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const wrapper = await openDetail()
    await checkAll(wrapper)
    const input = wrapper.get('input[type="file"]')
    const photo = new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'repair.png', { type: 'image/png' })
    Object.defineProperty(input.element, 'files', { configurable: true, value: [photo] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('[data-testid="repair-complete-submit-btn"]').trigger('click')
    await flushPromises()
    const uploadIndex = calls.findIndex(call => call.url === '/tickets/5/evidences' && call.method === 'post')
    const completeIndex = calls.findIndex(call => call.url === '/dispatches/3/complete' && call.method === 'post')
    expect(calls.filter(call => call.url === '/dispatches/3')).toHaveLength(1)
    expect(calls.findIndex(call => call.url === '/dispatches')).toBeGreaterThan(completeIndex)
    expect(uploadIndex).toBeGreaterThanOrEqual(0)
    expect(completeIndex).toBeGreaterThan(uploadIndex)
    const upload = calls[uploadIndex].data as FormData
    expect(upload.get('evidence_type')).toBe('REPAIR_PHOTO')
    expect((upload.get('files') as File).name).toBe('repair.png')
    expect(calls[completeIndex].data).toMatchObject({ electrical_safety_checked: true, repair_summary: '更换驱动' })
    expect(wrapper.text()).toContain('维修完工已提交')
    expect(wrapper.text()).toContain('本次完工记录（#11）')
    expect(calls.filter(call => call.url === '/repair-processes')).toHaveLength(0)
    wrapper.unmount()
  })

  it('retains the successful completion when the ticket detail refresh fails', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      if (config.url === '/tickets/5' && status === 'COMPLETED') {
        calls.push({ method: config.method, url: config.url, data: config.data })
        const response: AxiosResponse = {
          data: { error: { code: 'SERVICE_UNAVAILABLE', message: '工单详情暂不可用' } },
          status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(), config,
        }
        throw new AxiosError('unavailable', undefined, config, undefined, response)
      }
      return next(config)
    }
    const wrapper = await openDetail()
    await checkAll(wrapper)
    await wrapper.get('[data-testid="repair-complete-submit-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('维修完工已提交')
    expect(wrapper.get('[data-testid="repair-complete-submit-btn"]').attributes('disabled')).toBeDefined()
    expect(calls.filter(call => call.url === '/tickets/5')).toHaveLength(2)
    expect(calls.filter(call => call.url === '/repair-processes')).toHaveLength(0)
    wrapper.unmount()
  })

  it.each(['', '-2', '-1'])('blocks invalid material quantity %j and allows correction', async quantity => {
    const wrapper = await openDetail()
    await checkAll(wrapper)
    await wrapper.get('[data-testid="repair-material-add-btn"]').trigger('click')
    await wrapper.get('[data-testid="repair-material-name-0"]').setValue('驱动器')
    await wrapper.get('[data-testid="repair-material-qty-0"]').setValue(quantity)
    expect(wrapper.text()).toContain('耗材数量不能小于 0')
    expect(wrapper.get('[data-testid="repair-complete-submit-btn"]').attributes('disabled')).toBeDefined()
    expect(calls.some(call => call.url?.endsWith('/complete'))).toBe(false)
    await wrapper.get('[data-testid="repair-material-qty-0"]').setValue('2')
    expect(wrapper.text()).not.toContain('耗材数量不能小于 0')
    expect(wrapper.get('[data-testid="repair-complete-submit-btn"]').attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('keeps a pending dispatch actionable after an acceptance error', async () => {
    status = 'PENDING_ACCEPT'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      if (config.url === '/dispatches/3/accept') {
        const response: AxiosResponse = { data: { error: { code: 'SERVICE_UNAVAILABLE', message: '暂时无法接单' } }, status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(), config }
        throw new AxiosError('unavailable', undefined, config, undefined, response)
      }
      return next(config)
    }
    const wrapper = await openDetail()
    await wrapper.get('[data-testid="repair-accept-btn"]').trigger('click')
    await flushPromises()
    expect(useErrorBannerStore(pinia).banner?.code).toBe('SERVICE_UNAVAILABLE')
    expect(wrapper.get('[data-testid="repair-accept-btn"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.get('[data-testid="repair-arrival-checkin-btn"]').attributes('disabled')).toBeDefined()
    expect(wrapper.text()).not.toContain('接单成功')
    wrapper.unmount()
  })

  it.each([
    ['PENDING_ACCEPT', '2020-01-01T00:00:00Z', '2099-01-01T00:00:00Z', true],
    ['ACCEPTED', '2020-01-01T00:00:00Z', '2099-01-01T00:00:00Z', false],
    ['ACCEPTED', '2020-01-01T00:00:00Z', '2020-01-02T00:00:00Z', true],
    ['COMPLETED', '2020-01-01T00:00:00Z', '2020-01-02T00:00:00Z', false],
  ] as const)('marks overdue for %s with its applicable deadlines', async (state, acceptDeadline, repairDeadline, overdue) => {
    status = state
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/5') response.data.dispatches[0] = { ...response.data.dispatches[0], accept_deadline_at: acceptDeadline, repair_deadline_at: repairDeadline }
      return response
    }
    const wrapper = await openDetail()
    expect(wrapper.find('.overdue-text').exists()).toBe(overdue)
    expect(calls.some(call => call.method !== 'get')).toBe(false)
    wrapper.unmount()
  })

  it('reports a failed dispatch lookup and restores actions after retry', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let first = true
    apiClient.defaults.adapter = async config => {
      if (config.url === '/dispatches/3' && first) {
        first = false
        const response: AxiosResponse = { data: { error: { code: 'SERVICE_UNAVAILABLE', message: '维修任务暂不可用' } }, status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(), config }
        throw new AxiosError('unavailable', undefined, config, undefined, response)
      }
      return next(config)
    }
    const wrapper = await openDetail()
    expect(wrapper.text()).toContain('维修任务暂不可用')
    expect(wrapper.find('[data-testid="repair-arrival-checkin-btn"]').exists()).toBe(false)
    await wrapper.findAll('button').find(button => button.text() === '重新加载')!.trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="repair-arrival-checkin-btn"]').attributes('disabled')).toBeUndefined()
    expect(calls.some(call => call.method !== 'get')).toBe(false)
    wrapper.unmount()
  })

  it.each([
    ['PENDING_ACCEPT', true, false],
    ['ACCEPTED', false, true],
    ['REJECTED', false, false],
    ['COMPLETED', false, false],
    ['ESCALATED', false, false],
  ] as const)('gates acceptance and arrival for dispatch status %s', async (state, canAccept, canArrive) => {
    status = state
    const wrapper = await openDetail()
    expect(wrapper.find('[data-testid="repair-accept-btn"]').exists()).toBe(canAccept)
    expect(wrapper.get('[data-testid="repair-arrival-checkin-btn"]').attributes('disabled') === undefined).toBe(canArrive)
    expect(calls.some(call => call.method !== 'get')).toBe(false)
    wrapper.unmount()
  })

  it('preserves a rejection reason when confirmation is cancelled', async () => {
    status = 'PENDING_ACCEPT'
    const wrapper = await openDetail()
    await wrapper.get('[data-testid="repair-reject-btn"]').trigger('click')
    const reason = wrapper.get('[data-testid="repair-reject-reason-input"]')
    await reason.setValue('设备不足')
    await wrapper.get('[data-testid="repair-reject-confirm-btn"]').trigger('click')
    await respond('取消')
    expect(calls.some(call => call.url === '/dispatches/3/reject')).toBe(false)
    expect((reason.element as HTMLTextAreaElement).value).toBe('设备不足')
    wrapper.unmount()
  })

  it.each([
    ['4', 'owned by another technician'],
    ['999', 'missing'],
  ])('hides actions when dispatch %s is %s', async id => {
    const wrapper = await openDetail(id)
    expect(wrapper.text()).toContain('未找到对应的派工记录')
    expect(wrapper.find('[data-testid="repair-accept-btn"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="repair-arrival-checkin-btn"]').exists()).toBe(false)
    expect(wrapper.find('input[type="file"]').exists()).toBe(false)
    expect(calls.filter(call => call.url?.startsWith('/dispatches')).map(call => call.url)).toEqual([`/dispatches/${id}`])
    expect(calls.some(call => call.url?.startsWith('/tickets/'))).toBe(false)
    wrapper.unmount()
  })

  it('shows a completed repair, its safety record and inspection evidence', async () => {
    status = 'COMPLETED'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/5') response.data = { ...response.data, description: '路口灯损坏', evidences: [{ id: 12, evidence_type: 'INSPECTION_PHOTO' }] }
      return response
    }
    const wrapper = await openDetail()
    expect(wrapper.text()).toContain('本次完工记录（#11）')
    expect(wrapper.text()).toContain('路口灯损坏')
    expect(wrapper.text()).toContain('断电验电')
    expect(wrapper.text()).toContain('驱动故障')
    expect(wrapper.text()).toContain('更换驱动')
    expect(wrapper.text()).toContain('现场报障影像参照')
    wrapper.unmount()
  })

  it('refreshes a cached pending dispatch from the ticket detail', async () => {
    status = 'PENDING_ACCEPT'
    useDispatchesStore(pinia).myDispatches = [{ id: 3, ticket_id: 5, technician_account_id: technicianId, status } as DispatchRecordOut]
    const wrapper = await openDetail()
    expect(calls.filter(call => call.url !== '/health').map(call => call.url)).toEqual(['/tickets/5'])
    expect(wrapper.find('[data-testid="repair-accept-btn"]').exists()).toBe(true)
    status = 'COMPLETED'
    const start = calls.length
    await wrapper.findAll('button').find(button => button.text() === '刷新')!.trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="repair-accept-btn"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="repair-complete-submit-btn"]').attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('本次完工记录（#11）')
    expect(calls.slice(start).map(call => call.url)).toEqual(['/tickets/5'])
    wrapper.unmount()
  })

  it.each([
    { id: 4 },
    { ticket_id: 6 },
    { technician_account_id: 8 },
  ])('disables the cached dispatch when detail returns a different identity %j', async differentIdentity => {
    status = 'PENDING_ACCEPT'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/5') {
        response.data.dispatches = [{ ...response.data.dispatches[0], ...differentIdentity }]
      }
      return response
    }
    const wrapper = await openDetail()
    expect(wrapper.find('[data-testid="repair-accept-btn"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="repair-reject-btn"]').exists()).toBe(false)
    const complete = wrapper.find('[data-testid="repair-complete-submit-btn"]')
    expect(!complete.exists() || complete.attributes('disabled') !== undefined).toBe(true)
    wrapper.unmount()
  })

  it('shows only the completed process matching the dispatch, ticket and technician', async () => {
    status = 'COMPLETED'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/5') {
        response.data.repair_processes = [
          { ...completedProcess, id: 21, dispatch_record_id: 4, repair_summary: '另一派工维修记录' },
          { ...completedProcess, id: 22, ticket_id: 6, repair_summary: '另一工单维修记录' },
          { ...completedProcess, id: 23, technician_account_id: 8, repair_summary: '他人维修记录' },
          completedProcess,
        ]
      }
      return response
    }
    const wrapper = await openDetail()
    expect(wrapper.text()).toContain('本次完工记录（#11）')
    expect(wrapper.text()).not.toMatch(/另一派工维修记录|另一工单维修记录|他人维修记录/)
    wrapper.unmount()
  })

  it('rejects non-images, allows removing a pending photo and uploads a replacement', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const wrapper = await openDetail()
    const input = wrapper.get('input[type="file"]')
    expect(((input.element as HTMLInputElement).labels?.[0]?.textContent ?? '')).toContain('可选上传维修完工照片')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File(['text'], 'note.txt', { type: 'text/plain' })] })
    await input.trigger('change')
    await flushPromises()
    const error = wrapper.get('.tomori-field-error').text()
    expect(error).toContain('note.txt')
    expect(error).toContain(ERROR_CODE_TEXT.UNSUPPORTED_IMAGE_FORMAT)
    expect(calls.some(call => call.url === '/tickets/5/evidences')).toBe(false)
    const image = new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'repair.png', { type: 'image/png' })
    Object.defineProperty(input.element, 'files', { configurable: true, value: [image] })
    await input.trigger('change')
    await flushPromises()
    expect(wrapper.text()).toContain('repair.png')
    await wrapper.findAll('button').find(button => button.text() === '移除')!.trigger('click')
    expect(wrapper.text()).not.toContain('repair.png')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [image] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '上传维修照片 (1 张)')!.trigger('click')
    await flushPromises()
    const upload = calls.find(call => call.url === '/tickets/5/evidences')?.data as FormData
    expect(upload.get('evidence_type')).toBe('REPAIR_PHOTO')
    expect((upload.get('files') as File).name).toBe('repair.png')
    expect(wrapper.text()).toContain('维修照片上传成功')
    wrapper.unmount()
  })

  it.each([
    ['PENDING_DISPATCH', '待派工'],
    ['MANUAL_REVIEW', '人工复核'],
  ] as const)('rejects only with a valid reason and shows the returned ticket state %s', async (ticketStatus, expectedMessage) => {
    status = 'PENDING_ACCEPT'
    rejectionTicketStatus = ticketStatus
    const wrapper = await openDetail()
    await wrapper.get('[data-testid="repair-reject-btn"]').trigger('click')
    const reason = wrapper.get('[data-testid="repair-reject-reason-input"]')
    const submit = wrapper.get('[data-testid="repair-reject-confirm-btn"]')
    await reason.setValue('短')
    expect(submit.attributes('disabled')).toBeDefined()
    await reason.setValue('缺少设备')
    expect(submit.attributes('disabled')).toBeUndefined()
    await submit.trigger('click')
    await respond('确认拒单')
    expect(calls.find(call => call.url === '/dispatches/3/reject')?.data).toEqual({ reject_reason: '缺少设备' })
    const message = wrapper.get('.arco-alert-success').text()
    expect(message).toContain('已拒单')
    expect(message).toContain(expectedMessage)
    if (ticketStatus === 'MANUAL_REVIEW') expect(message).not.toContain('待派工')
    wrapper.unmount()
  })

  it('requires a reason before escalating and displays the resulting state', async () => {
    const wrapper = await openDetail()
    await wrapper.get('[data-testid="repair-escalate-btn"]').trigger('click')
    const submit = wrapper.findAll('button').find(button => button.text() === '确认异常升级')!
    expect(submit.attributes('disabled')).toBeDefined()
    await wrapper.get('textarea[placeholder^="请说明无法安全作业"]').setValue('需封路')
    await submit.trigger('click')
    await flushPromises()
    expect(calls.find(call => call.url === '/dispatches/3/escalate')?.data).toEqual({ escalate_reason: '需封路' })
    expect(wrapper.text()).toContain('已提交异常升级')
    wrapper.unmount()
  })

  it('blocks duplicate material codes and restores submission after removal', async () => {
    const wrapper = await openDetail()
    await checkAll(wrapper)
    const submit = wrapper.get('[data-testid="repair-complete-submit-btn"]')
    for (let i = 0; i < 2; i++) {
      await wrapper.get('[data-testid="repair-material-add-btn"]').trigger('click')
      await wrapper.get(`[data-testid="repair-material-code-${i}"]`).setValue('MAT-X')
      await wrapper.get(`[data-testid="repair-material-name-${i}"]`).setValue('灯具')
    }
    expect(submit.attributes('disabled')).toBeDefined()
    await wrapper.get('[data-testid="repair-material-remove-1"]').trigger('click')
    expect(submit.attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it.each([{ missing_items: ['power_isolated'] }, null])('retains the repair form on a server safety error with details %j', async details => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    const requests: Array<{ method: string | undefined, url: string | undefined, body: unknown, key: unknown }> = []
    apiClient.defaults.adapter = async config => {
      requests.push({
        method: config.method,
        url: config.url,
        body: typeof config.data === 'string' ? JSON.parse(config.data) : config.data,
        key: config.headers.get('Idempotency-Key'),
      })
      if (config.method === 'post' && config.url === '/dispatches/3/complete') {
        const response: AxiosResponse = { data: { error: { code: 'ELECTRICAL_SAFETY_CHECK_REQUIRED', message: '安全检查缺失', details } }, status: 422, statusText: 'Unprocessable Entity', headers: new AxiosHeaders(), config }
        throw new AxiosError('invalid', undefined, config, undefined, response)
      }
      return next(config)
    }
    const wrapper = await openDetail()
    await checkAll(wrapper)
    await wrapper.get('[data-testid="repair-root-cause-input"]').setValue('供电中断')
    const submit = wrapper.get('[data-testid="repair-complete-submit-btn"]')
    expect(submit.attributes('disabled')).toBeUndefined()
    const start = requests.length
    await submit.trigger('click')
    await flushPromises()

    expect(requests.slice(start)).toEqual([{
      method: 'post',
      url: '/dispatches/3/complete',
      body: {
        arrived_at: expect.stringMatching(/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$/),
        electrical_safety_checked: true,
        safety_checklist: {
          power_isolated: true,
          voltage_verified_zero: true,
          insulation_intact: true,
          grounding_connected: true,
          ppe_worn: true,
        },
        safety_note: '断电验电完成',
        root_cause: '供电中断',
        repair_summary: '更换驱动',
        materials: [],
      },
      key: expect.stringMatching(/^[A-Za-z0-9_-]{8,128}$/),
    }])
    expect(useErrorBannerStore(pinia).banner?.code).toBe('ELECTRICAL_SAFETY_CHECK_REQUIRED')
    expect(wrapper.get<HTMLTextAreaElement>('[data-testid="repair-safety-note-input"]').element.value).toBe('断电验电完成')
    expect(wrapper.get<HTMLTextAreaElement>('[data-testid="repair-process-note-input"]').element.value).toBe('更换驱动')
    expect(wrapper.get<HTMLInputElement>('[data-testid="repair-root-cause-input"]').element.value).toBe('供电中断')
    expect(wrapper.get('[data-testid="repair-arrival-checkin-btn"]').text()).toBe('已到场打卡')
    expect(wrapper.get<HTMLInputElement>('[data-testid="repair-safety-checkbox"] input').element.checked).toBe(true)
    for (const id of safetyIds) {
      expect(wrapper.get<HTMLInputElement>(`[data-testid="repair-safety-item-${id}"] input`).element.checked).toBe(true)
    }
    const powerIsolation = wrapper.get('[data-testid="repair-safety-item-power-isolated"]')
    expect(powerIsolation.element.closest('.is-missing-error') !== null).toBe(details !== null)
    expect(wrapper.text()).not.toContain('维修完工已提交')
    expect(submit.attributes('disabled')).toBeUndefined()
    await submit.trigger('click')
    await flushPromises()
    expect(requests.slice(start + 1)).toEqual([requests[start]])
    wrapper.unmount()
  })

  it('requires arrival and each safety item before submitting the complete payload', async () => {
    const wrapper = await openDetail()
    const complete = wrapper.get('[data-testid="repair-complete-submit-btn"]')
    expect(complete.attributes('disabled')).toBeDefined()
    const overall = wrapper.get('[data-testid="repair-safety-checkbox"]')
    const allInputs = [overall, ...safetyIds.map(id => wrapper.get(`[data-testid="repair-safety-item-${id}"]`))]
    for (const label of allInputs) {
      const checkbox = label.get('input').element as HTMLInputElement
      expect(checkbox.checked).toBe(false)
      expect(Array.from(checkbox.labels ?? [])).toContain(label.element)
    }
    await overall.get('input').setValue(true)
    for (const label of allInputs.slice(1)) expect((label.get('input').element as HTMLInputElement).checked).toBe(false)
    expect(complete.attributes('disabled')).toBeDefined()
    for (const id of safetyIds) await wrapper.get(`[data-testid="repair-safety-item-${id}"] input`).setValue(true)
    const safetyNote = wrapper.get('[data-testid="repair-safety-note-input"]')
    const repairNote = wrapper.get('[data-testid="repair-process-note-input"]')
    await safetyNote.setValue('断电验电完成')
    await repairNote.setValue('更换驱动')
    expect(complete.attributes('disabled')).toBeDefined()
    await wrapper.get('[data-testid="repair-arrival-checkin-btn"]').trigger('click')
    expect(complete.attributes('disabled')).toBeUndefined()
    await overall.get('input').setValue(false)
    expect(complete.attributes('disabled')).toBeDefined()
    await overall.get('input').setValue(true)
    expect(complete.attributes('disabled')).toBeUndefined()
    for (const field of [safetyNote, repairNote]) {
      const value = (field.element as HTMLTextAreaElement).value
      await field.setValue('  ')
      expect(complete.attributes('disabled')).toBeDefined()
      await field.setValue(value)
      expect(complete.attributes('disabled')).toBeUndefined()
    }
    for (const id of safetyIds) {
      const label = wrapper.get(`[data-testid="repair-safety-item-${id}"]`)
      const checkbox = label.get('input')
      expect(Array.from((checkbox.element as HTMLInputElement).labels ?? [])).toContain(label.element)
      expect((checkbox.element as HTMLInputElement).checked).toBe(true)
      expect(checkbox.attributes('disabled')).toBeUndefined()
      await checkbox.setValue(false)
      expect((checkbox.element as HTMLInputElement).checked).toBe(false)
      expect(complete.attributes('disabled')).toBeDefined()
      await complete.trigger('click')
      expect(calls.some(call => call.url === '/dispatches/3/complete')).toBe(false)
      await checkbox.setValue(true)
      expect(complete.attributes('disabled')).toBeUndefined()
    }
    await wrapper.get('[data-testid="repair-material-add-btn"]').trigger('click')
    expect(complete.attributes('disabled')).toBeDefined()
    await wrapper.get('[data-testid="repair-material-name-0"]').setValue('驱动器')
    await wrapper.get('[data-testid="repair-material-qty-0"]').setValue('1.5')
    expect(complete.attributes('disabled')).toBeUndefined()
    await complete.trigger('click')
    await flushPromises()
    const submitted = calls.find(call => call.url === '/dispatches/3/complete')
    expect(submitted?.data).toMatchObject({ electrical_safety_checked: true, safety_note: '断电验电完成', repair_summary: '更换驱动', safety_checklist: { power_isolated: true, voltage_verified_zero: true, insulation_intact: true, grounding_connected: true, ppe_worn: true }, materials: [{ material_name: '驱动器', quantity: 1.5 }] })
    expect((submitted?.data as { arrived_at: string }).arrived_at).toMatch(/^\d{4}-\d\d-\d\dT/)
    expect(wrapper.text()).toContain('维修完工已提交')
    wrapper.unmount()
  })

  it('loads a pending dispatch and accepts it before enabling check-in', async () => {
    status = 'PENDING_ACCEPT'
    const wrapper = await openDetail()
    expect(wrapper.get('[data-testid="repair-arrival-checkin-btn"]').attributes('disabled')).toBeDefined()
    await wrapper.get('[data-testid="repair-accept-btn"]').trigger('click')
    await flushPromises()
    expect(calls.some(call => call.url === '/dispatches/3/accept' && call.method === 'post')).toBe(true)
    expect(wrapper.get('[data-testid="repair-arrival-checkin-btn"]').attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('shows an error for an invalid dispatch ID without requesting dispatch data', async () => {
    const wrapper = await openDetail('invalid')
    expect(wrapper.text()).toContain('无效的派工编号')
    expect(calls.map(({ method, url }) => ({ method, url }))).toEqual([{ method: 'get', url: '/health' }])
    wrapper.unmount()
  })
})
