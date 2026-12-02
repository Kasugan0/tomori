import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ArcoVue from '@arco-design/web-vue'
import { AxiosHeaders } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import InspectionReportView from '@/views/inspection/InspectionReportView.vue'
import { setConfirmContext } from '@/shared/confirm'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useInspectionStore } from '@/stores/inspection'
import { useMetadataStore } from '@/stores/metadata'

const originalAdapter = apiClient.defaults.adapter
enableAutoUnmount(afterEach)
beforeEach(() => {
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
  vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
  useAuthStore(pinia).clearSession()
  useAuthStore(pinia).token = 'token'
  useAuthStore(pinia).roleCode = 'INSPECTOR'
  useInspectionStore(pinia).reset()
  useInspectionStore(pinia).lightingPointId = null
  useInspectionStore(pinia).regionId = null
  useInspectionStore(pinia).facilityAssetId = null
  useInspectionStore(pinia).sceneLightingHint = 'auto'
  useMetadataStore(pinia).points = []
  useMetadataStore(pinia).assets = []
})
afterEach(() => {
  useAuthStore(pinia).clearSession()
  const store = useInspectionStore(pinia)
  store.reset()
  store.lightingPointId = null
  store.regionId = null
  store.facilityAssetId = null
  store.sceneLightingHint = 'auto'
  useMetadataStore(pinia).points = []
  useMetadataStore(pinia).assets = []
  apiClient.defaults.adapter = originalAdapter
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

async function choosePoint(wrapper: ReturnType<typeof mount>, text: string) {
  await wrapper.get('[data-testid="inspection-pole-select"]').trigger('click')
  await flushPromises()
  const option = Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option')).find(item => item.textContent?.includes(text) && !item.closest('[style*="display: none"]'))
  expect(option).toBeDefined()
  option!.click()
  await flushPromises()
}

async function decision(text: string) {
  let dialog: Element | null = null
  await vi.waitFor(() => { dialog = document.querySelector('[role="dialog"][aria-label="更换点位确认"]'); expect(dialog?.contains(document.activeElement)).toBe(true) })
  const button = Array.from(dialog!.querySelectorAll('button')).find(item => item.textContent?.trim() === text)
  expect(button).toBeDefined()
  button!.click()
  await vi.waitFor(() => expect(dialog!.isConnected).toBe(false))
  await flushPromises()
}

describe('inspection with actual Arco controls', () => {
  it('rejects non-static image input without sending an analysis request', async () => {
    const calls: string[] = []
    apiClient.defaults.adapter = async config => {
      const url = config.url ?? ''
      calls.push(url)
      const data = url === '/health'
        ? { upload_limits: { max_files: 10, max_file_bytes: 15 * 1024 * 1024, ai_request_timeout_ms: 30000 } }
        : url === '/lighting-points' ? { items: [{ id: 2, point_code: 'P-2', name: '路口灯', region_id: 1 }], total: 1, page: 1, page_size: 100 } : { items: [], total: 0, page: 1, page_size: 100 }
      return { data, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/inspection/new', component: InspectionReportView }] })
    await router.push('/inspection/new')
    await router.isReady()
    const wrapper = mount({ template: '<router-view />' }, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
    setConfirmContext(wrapper.vm.$.appContext)
    await flushPromises()
    await choosePoint(wrapper, 'P-2')
    const input = wrapper.get('[data-testid="inspection-photo-input"]')
    expect(input.attributes('aria-label')).toBe('上传巡查静态图片')
    expect(input.attributes('disabled')).toBeUndefined()
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File(['not an image'], 'bad.mp4', { type: 'video/mp4' })] })
    await input.trigger('change')
    await flushPromises()
    expect(useInspectionStore(pinia).files).toHaveLength(0)
    expect(useInspectionStore(pinia).photoError).not.toBeNull()
    expect(calls).not.toContain('/tickets/ai-candidates')
    wrapper.unmount()
  })

  it('preserves analysis and selection on cancel, then discards it on confirmed point change', async () => {
    const calls: string[] = []
    apiClient.defaults.adapter = async config => {
      const url = config.url ?? ''
      calls.push(url)
      let data: unknown = { id: 5, ticket_no: 'T-5' }
      if (url === '/health') data = { upload_limits: { max_files: 10, max_file_bytes: 15 * 1024 * 1024, ai_request_timeout_ms: 30000 } }
      if (url === '/lighting-points') data = { items: [{ id: 2, point_code: 'P-2', name: '路口灯', region_id: 1 }, { id: 3, point_code: 'P-3', name: '桥头灯', region_id: 1 }], total: 2, page: 1, page_size: 100 }
      if (url === '/facility-assets') data = { items: [], total: 0, page: 1, page_size: 100 }
      if (url === '/tickets/ai-candidates') data = { ticket: { id: 5, ticket_no: 'T-5', lighting_point_id: 2, facility_asset_id: null, title: '疑似灭灯', fault_type: 'LAMP_OUT', description: null }, evidences: [{ id: 10, ai_result_json: { image_width: 100, image_height: 100, image_quality: { quality_grade: 'pass', scene_lighting: 'night', warnings: [] }, candidates: [{ candidate_id: 'c1', is_fault_candidate: true, candidate_fault_type: 'LAMP_OUT', raw_class: 'lamp_out', fused_confidence: 0.9, bbox_norm: [0.1, 0.2, 0.5, 0.8], opencv_roi_metrics: { fusion_status: 'consistent' }, suggested_severity_hint: 'none', diagnostic_summary: '疑似灭灯' }] } }] }
      return { data, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/inspection/new', component: InspectionReportView }] })
    await router.push('/inspection/new')
    await router.isReady()
    const wrapper = mount({ template: '<router-view />' }, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false, AuthImage: { template: '<div><slot /></div>' } } } })
    setConfirmContext(wrapper.vm.$.appContext)
    await flushPromises()
    await choosePoint(wrapper, 'P-2')
    const input = wrapper.get('[data-testid="inspection-photo-input"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'site.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('[data-testid="inspection-ai-analyze-btn"]').trigger('click')
    await flushPromises()
    const store = useInspectionStore(pinia)
    expect(store.hasAnalyzed).toBe(true)
    expect(wrapper.find('[data-testid="inspection-candidate-item-0"]').exists()).toBe(true)
    await choosePoint(wrapper, 'P-3')
    await decision('取消')
    expect(store.lightingPointId).toBe(2)
    expect(store.hasAnalyzed).toBe(true)
    expect(store.draftTicket?.id).toBe(5)
    expect(wrapper.get('[data-testid="inspection-pole-select"]').text()).toContain('P-2')
    await choosePoint(wrapper, 'P-3')
    await decision('清除本页结果并更换')
    expect(store.lightingPointId).toBe(3)
    expect(store.hasAnalyzed).toBe(false)
    expect(store.draftTicket).toBeNull()
    expect(store.files.map(file => file.name)).toEqual(['site.png'])
    expect(calls.some(url => url.endsWith('/confirm'))).toBe(false)
    wrapper.unmount()
  })
})
