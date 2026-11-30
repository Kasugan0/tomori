import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ElMessageBox } from 'element-plus'
import { flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { createMemoryHistory, createRouter } from 'vue-router'
import RepairDetailView from '@/views/repair/RepairDetailView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useDispatchesStore } from '@/stores/dispatches'

const originalAdapter = apiClient.defaults.adapter
const safetyIds = ['power-isolated', 'voltage-verified-zero', 'insulation-intact', 'grounding-connected', 'ppe-worn']
let status = 'ACCEPTED'
let calls: Array<{ method: string | undefined, url: string | undefined, data: unknown }>

beforeEach(() => {
  calls = []
  status = 'ACCEPTED'
  useDispatchesStore(pinia).myDispatches = []
  apiClient.defaults.adapter = async config => {
    const url = config.url ?? ''
    const data = typeof config.data === 'string' ? JSON.parse(config.data) : config.data
    calls.push({ method: config.method, url, data })
    if (url.endsWith('/reject')) status = 'REJECTED'
    if (url.endsWith('/accept')) status = 'ACCEPTED'
    if (url.endsWith('/complete')) status = 'COMPLETED'
    if (url.endsWith('/escalate')) status = 'ESCALATED'
    const dispatch = { id: 3, ticket_id: 5, status, region_id: 1, ticket_no: 'T-5', accept_deadline_at: '2099-01-01T00:00:00Z', repair_deadline_at: '2099-01-01T00:00:00Z', dispatched_at: '2026-01-01T00:00:00Z' }
    let response: unknown = dispatch
    if (url === '/dispatches') response = { items: [dispatch], total: 1, page: 1, page_size: 100 }
    if (url === '/tickets/5') response = { id: 5, ticket_no: 'T-5', evidences: [], status: 'IN_REPAIR' }
    if (url === '/repair-processes') response = { items: [], total: 0, page: 1, page_size: 100 }
    if (url.endsWith('/complete')) response = { dispatch, ticket: { id: 5, status: 'PENDING_ACCEPTANCE' }, repair_process_id: 1, material_usage_ids: [] }
    return { data: response, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
})
afterEach(() => { apiClient.defaults.adapter = originalAdapter; useDispatchesStore(pinia).myDispatches = []; vi.restoreAllMocks(); vi.unstubAllGlobals() })

async function openDetail(id = '3') {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/repairs/:dispatchId', component: RepairDetailView },
    { path: '/repairs', component: { template: '<div />' } },
  ] })
  await router.push(`/repairs/${id}`)
  await router.isReady()
  const wrapper = mount(RepairDetailView, { global: { plugins: [pinia, router], stubs: {
    ElCard: { template: '<div><slot name="header" /><slot /></div>' },
    ElAlert: { template: '<div><slot /></div>' },
    ElTag: { template: '<span><slot /></span>' },
    ElDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>' },
  } } })
  await flushPromises()
  return wrapper
}

async function checkAll(wrapper: ReturnType<typeof mount>) {
  await wrapper.get('[data-testid="repair-arrival-checkin-btn"]').trigger('click')
  await wrapper.get('[data-testid="repair-safety-checkbox"]').setValue(true)
  for (const id of safetyIds) await wrapper.get(`[data-testid="repair-safety-item-${id}"]`).setValue(true)
  await wrapper.get('[data-testid="repair-safety-note-input"]').setValue('断电验电完成')
  await wrapper.get('[data-testid="repair-process-note-input"]').setValue('更换驱动')
}

describe('repair detail workflow', () => {
  it.each([false, true])('shows the ticket identity when dispatch has no ticket number (detail fails=%s)', async detailFails => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      if (config.url === '/tickets/5' && detailFails) {
        const response: AxiosResponse = { data: { error: { code: 'SERVICE_UNAVAILABLE', message: '工单详情暂不可用' } }, status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(), config }
        throw new AxiosError('unavailable', undefined, config, undefined, response)
      }
      const response = await next(config)
      if (config.url === '/dispatches') response.data.items[0] = { ...response.data.items[0], ticket_no: undefined }
      return response
    }
    const wrapper = await openDetail()
    expect(wrapper.text()).toContain(detailFails ? '工单 #5' : 'T-5')
    if (detailFails) expect(useErrorBannerStore(pinia).banner?.code).toBe('SERVICE_UNAVAILABLE')
    expect(calls.some(call => call.method !== 'get')).toBe(false)
    wrapper.unmount()
  })

  it('displays an incomplete electrical safety record as incomplete', async () => {
    status = 'COMPLETED'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/repair-processes') response.data = [{ id: 11, dispatch_record_id: 3, arrived_at: '2026-01-01T00:00:00Z', electrical_safety_checked: false, safety_note: null, root_cause: '未知', repair_summary: '现场处置' }]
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
    expect(uploadIndex).toBeGreaterThanOrEqual(0)
    expect(completeIndex).toBeGreaterThan(uploadIndex)
    const upload = calls[uploadIndex].data as FormData
    expect(upload.get('evidence_type')).toBe('REPAIR_PHOTO')
    expect((upload.get('files') as File).name).toBe('repair.png')
    expect(calls[completeIndex].data).toMatchObject({ electrical_safety_checked: true, repair_summary: '更换驱动' })
    expect(wrapper.text()).toContain('维修完工已提交')
    wrapper.unmount()
  })

  it.each(['', '0', '-1'])('blocks invalid material quantity %j and allows correction', async quantity => {
    const wrapper = await openDetail()
    await checkAll(wrapper)
    await wrapper.get('[data-testid="repair-material-add-btn"]').trigger('click')
    await wrapper.get('[data-testid="repair-material-name-0"]').setValue('驱动器')
    await wrapper.get('[data-testid="repair-material-qty-0"]').setValue(quantity)
    expect(wrapper.text()).toContain('耗材数量必须大于 0')
    expect(wrapper.get('[data-testid="repair-complete-submit-btn"]').attributes('disabled')).toBeDefined()
    expect(calls.some(call => call.url?.endsWith('/complete'))).toBe(false)
    await wrapper.get('[data-testid="repair-material-qty-0"]').setValue('2')
    expect(wrapper.text()).not.toContain('耗材数量必须大于 0')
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
      if (config.url === '/dispatches' && config.method === 'get') response.data.items[0] = { ...response.data.items[0], accept_deadline_at: acceptDeadline, repair_deadline_at: repairDeadline }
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
      if (config.url === '/dispatches' && first) {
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
    vi.spyOn(ElMessageBox, 'confirm').mockRejectedValueOnce('cancel')
    const wrapper = await openDetail()
    await wrapper.get('[data-testid="repair-reject-btn"]').trigger('click')
    const reason = wrapper.get('[data-testid="repair-reject-reason-input"]')
    await reason.setValue('设备不足')
    await wrapper.get('[data-testid="repair-reject-confirm-btn"]').trigger('click')
    await flushPromises()
    expect(calls.some(call => call.url === '/dispatches/3/reject')).toBe(false)
    expect((reason.element as HTMLTextAreaElement).value).toBe('设备不足')
    wrapper.unmount()
  })

  it('does not expose repair actions for a dispatch absent from the current list', async () => {
    const wrapper = await openDetail('999')
    expect(wrapper.text()).toContain('未找到对应的派工记录')
    expect(wrapper.find('[data-testid="repair-accept-btn"]').exists()).toBe(false)
    expect(calls.some(call => call.url === '/dispatches')).toBe(true)
    expect(calls.some(call => call.url?.startsWith('/tickets/'))).toBe(false)
    wrapper.unmount()
  })

  it('shows a completed repair, its safety record and inspection evidence', async () => {
    status = 'COMPLETED'
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/repair-processes') response.data = [{ id: 11, dispatch_record_id: 3, arrived_at: '2026-01-01T00:00:00Z', electrical_safety_checked: true, safety_note: '断电验电', root_cause: '驱动故障', repair_summary: '更换驱动' }]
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

  it('rejects non-images, allows removing a pending photo and uploads a replacement', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const wrapper = await openDetail()
    const input = wrapper.get('input[type="file"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File(['text'], 'note.txt', { type: 'text/plain' })] })
    await input.trigger('change')
    await flushPromises()
    expect(wrapper.text()).toContain('JPEG')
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

  it('rejects only with a valid reason and confirmed dialog', async () => {
    status = 'PENDING_ACCEPT'
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockImplementation(() => Promise.resolve('confirm') as ReturnType<typeof ElMessageBox.confirm>)
    const wrapper = await openDetail()
    await wrapper.get('[data-testid="repair-reject-btn"]').trigger('click')
    const reason = wrapper.get('[data-testid="repair-reject-reason-input"]')
    const submit = wrapper.get('[data-testid="repair-reject-confirm-btn"]')
    await reason.setValue('短')
    expect(submit.attributes('disabled')).toBeDefined()
    await reason.setValue('缺少设备')
    expect(submit.attributes('disabled')).toBeUndefined()
    await submit.trigger('click')
    await flushPromises()
    expect(confirm).toHaveBeenCalledOnce()
    expect(calls.find(call => call.url === '/dispatches/3/reject')?.data).toEqual({ reject_reason: '缺少设备' })
    expect(wrapper.text()).toContain('已拒单')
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
    apiClient.defaults.adapter = async config => {
      if (config.url?.endsWith('/complete')) {
        const response: AxiosResponse = { data: { error: { code: 'ELECTRICAL_SAFETY_CHECK_REQUIRED', message: '安全检查缺失', details } }, status: 422, statusText: 'Unprocessable Entity', headers: new AxiosHeaders(), config }
        throw new AxiosError('invalid', undefined, config, undefined, response)
      }
      return next(config)
    }
    const wrapper = await openDetail()
    await checkAll(wrapper)
    await wrapper.get('[data-testid="repair-complete-submit-btn"]').trigger('click')
    await flushPromises()
    expect(useErrorBannerStore(pinia).banner?.code).toBe('ELECTRICAL_SAFETY_CHECK_REQUIRED')
    expect((wrapper.get('[data-testid="repair-safety-note-input"]').element as HTMLTextAreaElement).value).toBe('断电验电完成')
    expect(wrapper.text()).not.toContain('维修完工已提交')
    wrapper.unmount()
  })

  it('requires arrival and each safety item before submitting the complete payload', async () => {
    const wrapper = await openDetail()
    const complete = wrapper.get('[data-testid="repair-complete-submit-btn"]')
    expect(complete.attributes('disabled')).toBeDefined()
    await checkAll(wrapper)
    expect(complete.attributes('disabled')).toBeUndefined()
    for (const id of safetyIds) {
      const checkbox = wrapper.get(`[data-testid="repair-safety-item-${id}"]`)
      await checkbox.setValue(false)
      expect(complete.attributes('disabled')).toBeDefined()
      await checkbox.setValue(true)
      expect(complete.attributes('disabled')).toBeUndefined()
    }
    await wrapper.get('[data-testid="repair-material-add-btn"]').trigger('click')
    expect(complete.attributes('disabled')).toBeDefined()
    await wrapper.get('[data-testid="repair-material-name-0"]').setValue('驱动器')
    expect(complete.attributes('disabled')).toBeUndefined()
    await complete.trigger('click')
    await flushPromises()
    const submitted = calls.find(call => call.url === '/dispatches/3/complete')
    expect(submitted?.data).toMatchObject({ electrical_safety_checked: true, safety_note: '断电验电完成', repair_summary: '更换驱动', safety_checklist: { power_isolated: true, voltage_verified_zero: true, insulation_intact: true, grounding_connected: true, ppe_worn: true }, materials: [{ material_name: '驱动器', quantity: 1 }] })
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

  it('shows an error for an invalid dispatch ID without sending requests', async () => {
    const wrapper = await openDetail('invalid')
    expect(wrapper.text()).toContain('无效的派工编号')
    expect(calls).toHaveLength(0)
    wrapper.unmount()
  })
})
