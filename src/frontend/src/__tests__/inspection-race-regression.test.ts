import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import ArcoVue from '@arco-design/web-vue'
import { createMemoryHistory, createRouter } from 'vue-router'
import InspectionReportView from '@/views/inspection/InspectionReportView.vue'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useInspectionStore } from '@/stores/inspection'
import { useMetadataStore } from '@/stores/metadata'
import { validateStaticImageFiles } from '@/shared/upload'
import { useUploadLimitsStore } from '@/shared/uploadLimits'
import { confirmAction } from '@/shared/confirm'
import * as ticketApi from '@/api/tickets'
import type { AiCandidatesResponseOut, FaultTicketOut } from '@/shared/types'

vi.mock('@/shared/upload', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/shared/upload')>(),
  validateStaticImageFiles: vi.fn(),
}))
vi.mock('@/shared/confirm', () => ({ confirmAction: vi.fn() }))

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((done) => { resolve = done })
  return { promise, resolve }
}

beforeEach(() => {
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  const auth = useAuthStore(pinia)
  auth.clearSession()
  auth.token = 'token'
  const limits = useUploadLimitsStore(pinia)
  limits.limits = { max_files: 10, max_file_bytes: 15 * 1024 * 1024, ai_request_timeout_ms: 30000 }
  limits.status = 'ready'
  const store = useInspectionStore(pinia)
  store.reset()
  store.lightingPointId = 2
  store.manualMode = true
  const metadata = useMetadataStore(pinia)
  vi.spyOn(metadata, 'loadPoints').mockResolvedValue([])
  vi.spyOn(metadata, 'loadAssets').mockResolvedValue([])
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  useAuthStore(pinia).clearSession()
  useInspectionStore(pinia).reset()
})

async function openView() {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/inspection/new', component: InspectionReportView },
    { path: '/tickets/:id', component: { template: '<div />' } },
  ] })
  await router.push('/inspection/new')
  await router.isReady()
  const wrapper = mount(InspectionReportView, { global: { plugins: [pinia, router, ArcoVue] } })
  await flushPromises()
  return { wrapper, router }
}

function selectFile(wrapper: ReturnType<typeof mount>, file: File) {
  const input = wrapper.get('[data-testid="inspection-photo-input"]')
  Object.defineProperty(input.element, 'files', { configurable: true, value: [file] })
  return input.trigger('change')
}

describe('inspection asynchronous context', () => {
  it('blocks photo changes while an analysis is pending', async () => {
    const store = useInspectionStore(pinia)
    const response = deferred<AiCandidatesResponseOut>()
    vi.spyOn(ticketApi, 'analyzeAiCandidatesApi').mockReturnValueOnce(response.promise)
    store.setFiles([new File(['old'], 'old.png')])
    const pending = store.analyze('key')
    expect(() => store.setFiles([new File(['new'], 'new.png')])).toThrow('ANALYSIS_RESULT_UNKNOWN')
    await expect(store.submitConfirmedOrManual()).rejects.toThrow('ANALYSIS_RESULT_UNKNOWN')
    response.resolve({ ticket: { id: 7 } as FaultTicketOut, evidences: [] })
    await pending
    expect(store.draftTicket?.id).toBe(7)
    expect(store.hasAnalyzed).toBe(true)
    expect(store.analyzeInProgress).toBe(false)
  })

  it('retries the same analysis snapshot and key after the view is remounted', async () => {
    const store = useInspectionStore(pinia)
    const photo = new File(['old'], 'old.png')
    store.setFiles([photo])
    const api = vi.spyOn(ticketApi, 'analyzeAiCandidatesApi')
      .mockRejectedValueOnce({ httpStatus: 503, error: { code: 'SERVICE_UNAVAILABLE' } })
      .mockRejectedValueOnce({ httpStatus: 403, error: { code: 'FORBIDDEN_ROLE' } })
      .mockResolvedValueOnce({ ticket: { id: 7 } as FaultTicketOut, evidences: [] })
    const firstView = await openView()
    await expect(store.analyze('original-key')).rejects.toBeTruthy()
    expect(() => store.removeFile(0)).toThrow('ANALYSIS_RESULT_UNKNOWN')
    firstView.wrapper.unmount()
    const { wrapper } = await openView()
    expect(wrapper.get('[data-testid="inspection-analysis-recovery"]').text()).toContain('结果尚未确定')
    await wrapper.get('[data-testid="inspection-analysis-retry"]').trigger('click')
    await flushPromises()
    expect(store.pendingAnalysis).not.toBeNull()
    await wrapper.get('[data-testid="inspection-analysis-retry"]').trigger('click')
    await flushPromises()
    expect(api).toHaveBeenCalledTimes(3)
    expect(api.mock.calls[2]?.[1]).toBe('original-key')
    expect(api.mock.calls[2]?.[0]).toEqual(api.mock.calls[0]?.[0])
    expect(api.mock.calls[1]?.[1]).toBe('original-key')
    expect(api.mock.calls[1]?.[0]).toEqual(api.mock.calls[0]?.[0])
    expect(api.mock.calls[1]?.[0].lighting_point_id).toBe(2)
    expect(store.draftTicket?.id).toBe(7)
    expect(store.pendingAnalysis).toBeNull()
    wrapper.unmount()
  })

  it('shows an explicit recovery path when a pending marker survives a refresh', async () => {
    const auth = useAuthStore(pinia)
    auth.account = { id: 123 } as NonNullable<typeof auth.account>
    sessionStorage.setItem('inspection-analysis-pending:123', 'pending')
    const { wrapper } = await openView()
    expect(wrapper.get('[data-testid="inspection-analysis-recovery"]').text()).toContain('页面刷新后原照片无法恢复')
    vi.mocked(confirmAction).mockResolvedValueOnce(false).mockResolvedValueOnce(true)
    await wrapper.get('[data-testid="inspection-analysis-abandon"]').trigger('click')
    await flushPromises()
    expect(sessionStorage.getItem('inspection-analysis-pending:123')).toBe('pending')
    await wrapper.get('[data-testid="inspection-analysis-abandon"]').trigger('click')
    await flushPromises()
    expect(sessionStorage.getItem('inspection-analysis-pending:123')).toBeNull()
    expect(wrapper.find('[data-testid="inspection-analysis-recovery"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('blocks photo changes while a server draft exists', async () => {
    const store = useInspectionStore(pinia)
    store.setFiles([new File(['old'], 'old.png')])
    store.draftTicket = { id: 7 } as FaultTicketOut
    store.hasAnalyzed = true
    const { wrapper } = await openView()
    expect((wrapper.get('[data-testid="inspection-photo-input"]').element as HTMLInputElement).disabled).toBe(true)
    expect(() => store.removeFile(0)).toThrow('ANALYSIS_DRAFT_EXISTS')
    expect(store.files[0]?.name).toBe('old.png')
    expect(store.draftTicket?.id).toBe(7)
    wrapper.unmount()
  })

  it('retains analysis on cancellation or invalid selection and clears it on confirmed removal', async () => {
    const store = useInspectionStore(pinia)
    store.setFiles([new File(['old'], 'old.png')])
    store.hasAnalyzed = true
    const { wrapper } = await openView()
    vi.mocked(validateStaticImageFiles).mockResolvedValueOnce({ valid: false, code: 'UNSUPPORTED_IMAGE_FORMAT', message: 'invalid' })
    await selectFile(wrapper, new File(['bad'], 'bad.png'))
    await flushPromises()
    expect(store.files[0]?.name).toBe('old.png')
    expect(store.hasAnalyzed).toBe(true)
    vi.mocked(confirmAction).mockResolvedValueOnce(false).mockResolvedValueOnce(true)
    await wrapper.get('[aria-label="移除第 1 张图片 old.png"]').trigger('click')
    await flushPromises()
    expect(store.hasAnalyzed).toBe(true)
    expect(store.files).toHaveLength(1)
    await wrapper.get('[aria-label="移除第 1 张图片 old.png"]').trigger('click')
    await flushPromises()
    expect(store.files).toHaveLength(0)
    expect(store.draftTicket).toBeNull()
    expect(store.hasAnalyzed).toBe(false)
    wrapper.unmount()
  })

  it('blocks selection on a health error and allows retry', async () => {
    const limits = useUploadLimitsStore(pinia)
    limits.status = 'idle'
    limits.limits = null
    const load = vi.spyOn(limits, 'load')
      .mockImplementationOnce(async () => { limits.status = 'error'; throw new Error('offline') })
      .mockImplementationOnce(async () => {
        const result = { max_files: 2, max_file_bytes: 1000, ai_request_timeout_ms: 30000 }
        limits.limits = result
        limits.status = 'ready'
        return result
      })
    const { wrapper } = await openView()
    expect((wrapper.get('[data-testid="inspection-photo-input"]').element as HTMLInputElement).disabled).toBe(true)
    expect(wrapper.text()).toContain('上传限制获取失败')
    await wrapper.get('[data-testid="inspection-upload-limits-retry"]').trigger('click')
    await flushPromises()
    expect(load).toHaveBeenCalledTimes(2)
    expect((wrapper.get('[data-testid="inspection-photo-input"]').element as HTMLInputElement).disabled).toBe(false)
    expect(wrapper.text()).toContain('1–2')
    wrapper.unmount()
  })

  it('rejects files exceeding the health limits before local validation', async () => {
    const limits = useUploadLimitsStore(pinia)
    limits.limits = { max_files: 1, max_file_bytes: 1, ai_request_timeout_ms: 30000 }
    const { wrapper } = await openView()
    await selectFile(wrapper, new File(['too large'], 'large.png', { type: 'image/png' }))
    expect(useInspectionStore(pinia).photoError?.code).toBe('IMAGE_SIZE_EXCEEDED')
    const input = wrapper.get('[data-testid="inspection-photo-input"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File(['a'], 'a.png'), new File(['b'], 'b.png')] })
    await input.trigger('change')
    expect(useInspectionStore(pinia).photoError?.code).toBe('TOO_MANY_FILES')
    wrapper.unmount()
  })

  it('keeps the latest selection when validations finish out of order', async () => {
    const first = deferred<Awaited<ReturnType<typeof validateStaticImageFiles>>>()
    const second = deferred<Awaited<ReturnType<typeof validateStaticImageFiles>>>()
    vi.mocked(validateStaticImageFiles).mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)
    const { wrapper } = await openView()
    await selectFile(wrapper, new File(['a'], 'first.png', { type: 'image/png' }))
    await selectFile(wrapper, new File(['b'], 'second.png', { type: 'image/png' }))
    second.resolve({ valid: true })
    await flushPromises()
    first.resolve({ valid: false, code: 'UNSUPPORTED_IMAGE_FORMAT', message: 'invalid' })
    await flushPromises()
    expect(useInspectionStore(pinia).files.map(file => file.name)).toEqual(['second.png'])
    expect(useInspectionStore(pinia).photoError).toBeNull()
    wrapper.unmount()
  })

  it.each(['session', 'unmount'] as const)('ignores file validation after %s changes', async (change) => {
    const check = deferred<Awaited<ReturnType<typeof validateStaticImageFiles>>>()
    vi.mocked(validateStaticImageFiles).mockReturnValueOnce(check.promise)
    const { wrapper } = await openView()
    await selectFile(wrapper, new File(['a'], 'old.png', { type: 'image/png' }))
    if (change === 'session') useAuthStore(pinia).clearSession()
    else wrapper.unmount()
    check.resolve({ valid: true })
    await flushPromises()
    expect(useInspectionStore(pinia).files).toEqual([])
    if (change === 'session') wrapper.unmount()
  })

  it('does not reset or navigate after a pending submission changes session', async () => {
    const store = useInspectionStore(pinia)
    const result = deferred<Awaited<ReturnType<typeof store.submitConfirmedOrManual>>>()
    vi.spyOn(store, 'submitConfirmedOrManual').mockReturnValueOnce(result.promise)
    vi.mocked(confirmAction).mockResolvedValueOnce(true)
    const { wrapper, router } = await openView()
    await wrapper.get('[data-testid="inspection-submit-btn"]').trigger('click')
    await flushPromises()
    useAuthStore(pinia).clearSession()
    store.lightingPointId = 3
    store.description = 'new session'
    result.resolve({ id: 5, ticket_no: 'T-5' } as Awaited<ReturnType<typeof store.submitConfirmedOrManual>>)
    await flushPromises()
    expect(store.lightingPointId).toBe(3)
    expect(store.description).toBe('new session')
    expect(router.currentRoute.value.path).toBe('/inspection/new')
    wrapper.unmount()
  })

  it('does not submit when the form changes during confirmation', async () => {
    const confirmation = deferred<boolean>()
    vi.mocked(confirmAction).mockReturnValueOnce(confirmation.promise)
    const store = useInspectionStore(pinia)
    const submit = vi.spyOn(store, 'submitConfirmedOrManual')
    const { wrapper } = await openView()
    await wrapper.get('[data-testid="inspection-submit-btn"]').trigger('click')
    store.description = 'changed while confirming'
    confirmation.resolve(true)
    await flushPromises()
    expect(submit).not.toHaveBeenCalled()
    wrapper.unmount()
  })
})
