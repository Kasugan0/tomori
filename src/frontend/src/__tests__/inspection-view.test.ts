import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { ElMessageBox } from 'element-plus'
import { createMemoryHistory, createRouter } from 'vue-router'
import InspectionReportView from '@/views/inspection/InspectionReportView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useInspectionStore } from '@/stores/inspection'
import { useMetadataStore } from '@/stores/metadata'

const originalAdapter = apiClient.defaults.adapter
let calls: Array<{ url: string, body: unknown }>
let ticketError = false
let visionUnavailable: string | null = null
let qualityFail = false

beforeEach(() => {
  calls = []
  ticketError = false
  visionUnavailable = null
  qualityFail = false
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
  apiClient.defaults.adapter = async config => {
    const url = config.url ?? ''
    const body = typeof config.data === 'string' ? JSON.parse(config.data) : config.data
    calls.push({ url, body })
    if (url === '/tickets/ai-candidates' && visionUnavailable) {
      const response: AxiosResponse = { data: { error: { code: visionUnavailable, message: '视觉服务不可用' } }, status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(), config }
      throw new AxiosError('unavailable', undefined, config, undefined, response)
    }
    if (url === '/tickets' && ticketError) {
      const response: AxiosResponse = { data: { error: { code: 'DUPLICATE_ACTIVE_TICKET', message: '已有工单' } }, status: 409, statusText: 'Conflict', headers: new AxiosHeaders(), config }
      throw new AxiosError('conflict', undefined, config, undefined, response)
    }
    let data: unknown = { id: 5, ticket_no: 'T-5' }
    if (url === '/lighting-points') data = { items: [{ id: 2, point_code: 'P-2', name: '路口灯', region_id: 1, road_name: '东路' }, { id: 3, point_code: 'P-3', name: '桥头灯', region_id: 1, road_name: '西路' }], total: 2, page: 1, page_size: 100 }
    if (url === '/facility-assets') data = { items: [{ id: 8, lighting_point_id: 2, asset_code: 'A-8', name: '灯具' }], total: 1, page: 1, page_size: 100 }
    if (url === '/tickets/ai-candidates') data = { ticket: { id: 5, ticket_no: 'T-5', lighting_point_id: 2, facility_asset_id: null, title: '疑似灭灯', fault_type: 'LAMP_OUT', description: null }, evidences: [{ id: 10, ai_result_json: { image_width: 100, image_height: 100, image_quality: { quality_grade: qualityFail ? 'fail' : 'pass', scene_lighting: 'night', warnings: qualityFail ? ['模糊'] : [] }, candidates: [{ candidate_id: 'c1', is_fault_candidate: true, candidate_fault_type: 'LAMP_OUT', raw_class: 'lamp_out', fused_confidence: 0.9, bbox_norm: [0.1, 0.2, 0.5, 0.8], opencv_roi_metrics: { fusion_status: 'consistent' }, suggested_severity_hint: 'none', diagnostic_summary: '疑似灭灯' }] } }] }
    return { data, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
})
afterEach(() => { apiClient.defaults.adapter = originalAdapter; vi.restoreAllMocks(); vi.unstubAllGlobals(); useInspectionStore(pinia).reset(); useAuthStore(pinia).clearSession() })

async function openInspection() {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/inspection/new', component: InspectionReportView },
    { path: '/tickets/:ticketId', component: { template: '<div />' } },
  ] })
  await router.push('/inspection/new')
  await router.isReady()
  const wrapper = mount({ template: '<router-view />' }, { global: { plugins: [pinia, router], stubs: {
    ElSelect: { props: ['modelValue'], emits: ['update:modelValue', 'change'], template: '<select :value="modelValue" @change="e => { const v = e.target.value; const x = v !== \u0027\u0027 && !isNaN(Number(v)) ? Number(v) : v; $emit(\u0027update:modelValue\u0027, x); $emit(\u0027change\u0027, x) }"><option value=""></option><slot /></select>' },
    ElOption: { props: ['value', 'label'], template: '<option :value="value">{{ label }}</option>' },
    ElAlert: { template: '<div><slot name="title" /><slot /></div>' },
    ElTag: { template: '<span><slot /></span>' }, ElSwitch: true,
    AuthImage: { props: ['variant', 'src'], template: '<div data-testid="test-image" :data-variant="variant" :data-src="src"><slot /></div>' },
    ElDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>' },
  } } })
  await flushPromises()
  return { wrapper, router }
}

describe('inspection reporting', () => {
  it.each([false, true])('allows navigation with unsaved description=%s after any required confirmation', async unsaved => {
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockImplementation(() => Promise.resolve('confirm') as ReturnType<typeof ElMessageBox.confirm>)
    const { wrapper, router } = await openInspection()
    if (unsaved) await wrapper.get('[data-testid="inspection-fault-desc-input"]').setValue('现场备注')
    await router.push('/tickets/5')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/tickets/5')
    expect(confirm).toHaveBeenCalledTimes(unsaved ? 1 : 0)
    expect(calls.some(call => call.url === '/tickets')).toBe(false)
    wrapper.unmount()
  })

  it('clears the local AI result only after confirming a point change', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockImplementation(() => Promise.resolve('confirm') as ReturnType<typeof ElMessageBox.confirm>)
    const { wrapper } = await openInspection()
    const pointSelect = wrapper.get('[data-testid="inspection-pole-select"]')
    await pointSelect.setValue('2')
    const input = wrapper.get('[data-testid="inspection-photo-input"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'site.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('[data-testid="inspection-ai-analyze-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="inspection-candidate-item-0"]').exists()).toBe(true)
    await pointSelect.setValue('3')
    await flushPromises()
    const inspection = useInspectionStore(pinia)
    expect(confirm).toHaveBeenCalledOnce()
    expect(inspection.lightingPointId).toBe(3)
    expect(inspection.draftTicket).toBeNull()
    expect(inspection.hasAnalyzed).toBe(false)
    expect(inspection.evidences).toEqual([])
    expect(inspection.files.map(file => file.name)).toEqual(['site.png'])
    expect(calls.some(call => call.url.endsWith('/confirm'))).toBe(false)
    wrapper.unmount()
  })

  it.each(['warn', 'fail'] as const)('shows fallback quality guidance and the model disclaimer for %s', async grade => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/ai-candidates') {
        response.data.evidences[0].ai_result_json.image_quality = { quality_grade: grade, scene_lighting: 'night', warnings: [] }
        response.data.evidences[0].ai_result_json.disclaimer = '识别结果仅供人工参考'
      }
      return response
    }
    const { wrapper } = await openInspection()
    await wrapper.get('[data-testid="inspection-pole-select"]').setValue('2')
    const input = wrapper.get('[data-testid="inspection-photo-input"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'site.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('[data-testid="inspection-ai-analyze-btn"]').trigger('click')
    await flushPromises()
    if (grade === 'fail') expect(wrapper.get('[data-code="IMAGE_QUALITY_FAIL"]').attributes('title')).toContain('第 1 张质量不合格（画面过暗、过曝或模糊）')
    else expect(wrapper.find('[data-code="IMAGE_QUALITY_FAIL"]').exists()).toBe(false)
    expect(wrapper.find('[title="识别结果仅供人工参考"]').exists()).toBe(true)
    expect(wrapper.get('[data-testid="inspection-candidate-confirm-0"]').attributes('disabled') !== undefined).toBe(grade === 'fail')
    expect(calls.some(call => call.url.endsWith('/confirm'))).toBe(false)
    wrapper.unmount()
  })

  it('shows the manual-report guidance when analysis detects no targets', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/ai-candidates') response.data = { ticket: null, evidences: [{ id: 10, ai_result_json: { image_width: 100, image_height: 100, image_quality: { quality_grade: 'pass', warnings: [] }, candidates: [] } }] }
      return response
    }
    const { wrapper } = await openInspection()
    await wrapper.get('[data-testid="inspection-pole-select"]').setValue('2')
    const input = wrapper.get('[data-testid="inspection-photo-input"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'empty.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('[data-testid="inspection-ai-analyze-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="inspection-candidates-empty"]').text()).toContain('未识别到路灯目标，请手动填报')
    expect(wrapper.findAll('[data-testid^="inspection-candidate-item-"]')).toHaveLength(0)
    expect(useInspectionStore(pinia).draftTicket).toBeNull()
    wrapper.unmount()
  })

  it('switches between the original image with interactive boxes and the annotated image', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/ai-candidates') {
        response.data.evidences[0].ai_result_json.original_image_url = '/images/original.png'
        response.data.evidences[0].ai_result_json.annotated_image_url = '/images/annotated.png'
      }
      return response
    }
    const { wrapper } = await openInspection()
    await wrapper.get('[data-testid="inspection-pole-select"]').setValue('2')
    const input = wrapper.get('[data-testid="inspection-photo-input"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'site.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('[data-testid="inspection-ai-analyze-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="test-image"]').attributes('data-src')).toBe('/images/original.png')
    expect(wrapper.find('[data-testid="inspection-candidate-bbox-0"]').exists()).toBe(true)
    const toggle = wrapper.findAll('label').find(label => label.text().includes('查看后端标注图'))!.get('input')
    await toggle.setValue(true)
    expect(wrapper.get('[data-testid="test-image"]').attributes('data-variant')).toBe('annotated')
    expect(wrapper.get('[data-testid="test-image"]').attributes('data-src')).toBe('/images/annotated.png')
    expect(wrapper.find('[data-testid="inspection-candidate-bbox-0"]').exists()).toBe(false)
    await toggle.setValue(false)
    expect(wrapper.get('[data-testid="test-image"]').attributes('data-variant')).toBe('raw')
    expect(wrapper.find('[data-testid="inspection-candidate-bbox-0"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('limits point choices to active inspection authorizations', async () => {
    const scope = { id: 1, account_id: 1, region_id: 1, region_name: '东区', scope_type: 'INSPECT' as const, is_active: true, valid_from: '2026-01-01', valid_to: null, granted_by_account_id: null, remark: null, created_at: '2026-01-01' }
    useAuthStore(pinia).scopeAuthorizations = [scope, { ...scope, id: 2, region_id: 2, is_active: false }, { ...scope, id: 3, region_id: 2, scope_type: 'REPAIR' }]
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/lighting-points') response.data.items[1].region_id = 2
      return response
    }
    const { wrapper } = await openInspection()
    const options = wrapper.get('[data-testid="inspection-pole-select"]').findAll('option').map(option => option.text())
    expect(options).toContain('P-2 · 路口灯')
    expect(options).not.toContain('P-3 · 桥头灯')
    wrapper.unmount()
  })

  it('shows image quality warnings while allowing a candidate to be reviewed', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/ai-candidates') response.data.evidences[0].ai_result_json.image_quality = { quality_grade: 'warn', scene_lighting: 'night', warnings: ['图像偏暗', '存在模糊'] }
      return response
    }
    const { wrapper } = await openInspection()
    await wrapper.get('[data-testid="inspection-pole-select"]').setValue('2')
    const lighting = wrapper.findAll('select').find(select => select.find('option[value="night"]').exists())!
    await lighting.setValue('night')
    const input = wrapper.get('[data-testid="inspection-photo-input"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'site.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('[data-testid="inspection-ai-analyze-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.find('[title="第 1 张图像质量提示：图像偏暗；存在模糊"]').exists()).toBe(true)
    expect((calls.find(call => call.url === '/tickets/ai-candidates')?.body as FormData).get('scene_lighting_hint')).toBe('night')
    expect(wrapper.get('[data-testid="inspection-candidate-confirm-0"]').attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('shows normal lit and daytime unpowered references without creating a fault', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/tickets/ai-candidates') response.data = { ticket: null, evidences: [{ id: 10, ai_result_json: { image_width: 100, image_height: 100, image_quality: { quality_grade: 'pass', warnings: [] }, candidates: [
        { candidate_id: 'ref-1', is_fault_candidate: false, candidate_fault_type: null, raw_class: 'lamp_on', visual_signal_state: 'NORMAL_LIT', fused_confidence: 0.9, bbox_norm: [0.1, 0.2, 0.5, 0.8], opencv_roi_metrics: { fusion_status: 'consistent' }, suggested_severity_hint: 'none' },
        { candidate_id: 'ref-2', is_fault_candidate: false, candidate_fault_type: null, raw_class: 'lamp_off', visual_signal_state: 'DAYTIME_UNPOWERED_EXPECTED', fused_confidence: 0.8, bbox_norm: [0.3, 0.2, 0.7, 0.8], opencv_roi_metrics: { fusion_status: 'consistent' }, suggested_severity_hint: 'none' },
      ] } }] }
      return response
    }
    const { wrapper } = await openInspection()
    await wrapper.get('[data-testid="inspection-pole-select"]').setValue('2')
    const input = wrapper.get('[data-testid="inspection-photo-input"]')
    const photo = new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'normal.png', { type: 'image/png' })
    Object.defineProperty(input.element, 'files', { configurable: true, value: [photo] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('[data-testid="inspection-ai-analyze-btn"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('正常亮灯参照 · 不生成故障')
    expect(wrapper.text()).toContain('白天正常灭灯参照 · 不生成故障')
    const showReferences = wrapper.findAll('label').find(label => label.text().includes('显示夜间亮灯/白天灭灯参照框'))!.get('input')
    await showReferences.setValue(false)
    expect(wrapper.findAll('[data-testid^="inspection-candidate-item-"]')).toHaveLength(0)
    await showReferences.setValue(true)
    expect(wrapper.findAll('[data-testid^="inspection-candidate-item-"]')).toHaveLength(2)
    expect(useInspectionStore(pinia).draftTicket).toBeNull()
    expect(useInspectionStore(pinia).faultCandidates).toHaveLength(0)
    wrapper.unmount()
  })

  it('removes a selected photo before analysis and disables analysis when none remain', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const { wrapper } = await openInspection()
    await wrapper.get('[data-testid="inspection-pole-select"]').setValue('2')
    const png = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])
    const input = wrapper.get('[data-testid="inspection-photo-input"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([png], 'first.png', { type: 'image/png' }), new File([png], 'second.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('button[aria-label="移除第 1 张图片 first.png"]').trigger('click')
    expect(wrapper.text()).not.toContain('first.png')
    expect(wrapper.text()).toContain('second.png')
    expect(wrapper.get('[data-testid="inspection-ai-analyze-btn"]').attributes('disabled')).toBeUndefined()
    await wrapper.get('button[aria-label="移除第 1 张图片 second.png"]').trigger('click')
    expect(wrapper.get('[data-testid="inspection-ai-analyze-btn"]').attributes('disabled')).toBeDefined()
    expect(calls.some(call => call.url === '/tickets/ai-candidates')).toBe(false)
    wrapper.unmount()
  })

  it('discards local analysis after confirming a different point', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    vi.spyOn(ElMessageBox, 'confirm').mockImplementation(() => Promise.resolve('confirm') as ReturnType<typeof ElMessageBox.confirm>)
    const { wrapper } = await openInspection()
    const point = wrapper.get('[data-testid="inspection-pole-select"]')
    await point.setValue('2')
    const input = wrapper.get('[data-testid="inspection-photo-input"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'site.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('[data-testid="inspection-ai-analyze-btn"]').trigger('click')
    await flushPromises()
    await point.setValue('3')
    await flushPromises()
    expect(useInspectionStore(pinia).lightingPointId).toBe(3)
    expect(useInspectionStore(pinia).hasAnalyzed).toBe(false)
    expect(wrapper.find('[data-testid="inspection-candidate-item-0"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it('synchronizes an asset change to the existing AI draft', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    let patch: unknown
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      if (config.url === '/tickets/5' && config.method === 'patch') {
        patch = JSON.parse(String(config.data))
        return { data: { id: 5, ticket_no: 'T-5', lighting_point_id: 2, facility_asset_id: (patch as { facility_asset_id: number | null }).facility_asset_id, title: '疑似灭灯', fault_type: 'LAMP_OUT', description: null }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
      }
      return next(config)
    }
    const { wrapper } = await openInspection()
    await wrapper.get('[data-testid="inspection-pole-select"]').setValue('2')
    const input = wrapper.get('[data-testid="inspection-photo-input"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'site.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('[data-testid="inspection-ai-analyze-btn"]').trigger('click')
    await flushPromises()
    await wrapper.get('select[placeholder="未选择（按点位与故障类型分级）"]').setValue('8')
    await flushPromises()
    expect(patch).toEqual({ facility_asset_id: 8 })
    expect(useInspectionStore(pinia).facilityAssetId).toBe(8)
    expect(useInspectionStore(pinia).draftTicket?.facility_asset_id).toBe(8)
    await wrapper.get('select[placeholder="未选择（按点位与故障类型分级）"]').setValue('')
    await flushPromises()
    expect(patch).toEqual({ facility_asset_id: null })
    expect(useInspectionStore(pinia).facilityAssetId).toBeNull()
    expect(useInspectionStore(pinia).draftTicket?.facility_asset_id).toBeNull()
    wrapper.unmount()
  })

  it('restores the previous asset if synchronizing the AI draft fails', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      if (config.url === '/tickets/5' && config.method === 'patch') {
        const response: AxiosResponse = { data: { error: { code: 'SERVER_ERROR', message: '保存失败' } }, status: 500, statusText: 'Error', headers: new AxiosHeaders(), config }
        throw new AxiosError('failed', undefined, config, undefined, response)
      }
      return next(config)
    }
    const { wrapper } = await openInspection()
    await wrapper.get('[data-testid="inspection-pole-select"]').setValue('2')
    const input = wrapper.get('[data-testid="inspection-photo-input"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'site.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('[data-testid="inspection-ai-analyze-btn"]').trigger('click')
    await flushPromises()
    await wrapper.get('select[placeholder="未选择（按点位与故障类型分级）"]').setValue('8')
    await flushPromises()
    expect(useInspectionStore(pinia).facilityAssetId).toBeNull()
    expect(wrapper.find('[data-testid="inspection-candidate-item-0"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it('allows rejecting a candidate and requires an explanation for a flicker reclassification', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    vi.spyOn(ElMessageBox, 'confirm').mockImplementation(() => Promise.resolve('confirm') as ReturnType<typeof ElMessageBox.confirm>)
    const { wrapper } = await openInspection()
    await wrapper.get('[data-testid="inspection-pole-select"]').setValue('2')
    const input = wrapper.get('[data-testid="inspection-photo-input"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'site.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('[data-testid="inspection-ai-analyze-btn"]').trigger('click')
    await flushPromises()
    await wrapper.get('[data-testid="inspection-candidate-reject-0"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="inspection-candidate-item-0"]').text()).toContain('已剔除')
    await wrapper.get('[data-testid="inspection-candidate-edit-0"]').trigger('click')
    await wrapper.findAll('select').at(-1)!.setValue('FLICKERING')
    await wrapper.findAll('button').find(button => button.text() === '保存改判')!.trigger('click')
    expect(wrapper.get('[data-testid="inspection-candidate-item-0"]').text()).toContain('已剔除')
    await wrapper.get('textarea[placeholder="可填写修改理由或现场人工依据"]').setValue('现场观察到闪烁')
    await wrapper.findAll('button').find(button => button.text() === '保存改判')!.trigger('click')
    expect(wrapper.get('[data-testid="inspection-candidate-item-0"]').text()).toContain('已人工改判')
    expect(useInspectionStore(pinia).manualNote).toBe('现场观察到闪烁')
    wrapper.unmount()
  })

  it('keeps the original point and AI draft when a point change is cancelled', async () => {
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const confirm = vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel')
    const { wrapper } = await openInspection()
    const pointSelect = wrapper.get('[data-testid="inspection-pole-select"]')
    await pointSelect.setValue('2')
    const input = wrapper.get('[data-testid="inspection-photo-input"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'site.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('[data-testid="inspection-ai-analyze-btn"]').trigger('click')
    await flushPromises()
    await pointSelect.setValue('3')
    await flushPromises()
    expect(confirm).toHaveBeenCalledOnce()
    expect((pointSelect.element as HTMLSelectElement).value).toBe('2')
    expect(wrapper.find('[data-testid="inspection-candidate-item-0"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it.each([false, true])('gates candidate confirmation on image quality (failed=%s)', async failed => {
    qualityFail = failed
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    vi.spyOn(ElMessageBox, 'confirm').mockImplementation(() => Promise.resolve('confirm') as ReturnType<typeof ElMessageBox.confirm>)
    const { wrapper, router } = await openInspection()
    await wrapper.get('[data-testid="inspection-pole-select"]').setValue('2')
    const input = wrapper.get('[data-testid="inspection-photo-input"]')
    const file = new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'site.png', { type: 'image/png' })
    Object.defineProperty(input.element, 'files', { configurable: true, value: [file] })
    await input.trigger('change')
    await flushPromises()
    await wrapper.get('[data-testid="inspection-ai-analyze-btn"]').trigger('click')
    await flushPromises()
    const candidate = wrapper.get('[data-testid="inspection-candidate-confirm-0"]')
    const submit = wrapper.get('[data-testid="inspection-submit-btn"]')
    expect(submit.attributes('disabled')).toBeDefined()
    if (failed) {
      expect(candidate.attributes('disabled')).toBeDefined()
      expect(wrapper.get('[data-testid="inspection-photo-error"]').attributes('data-code')).toBe('IMAGE_QUALITY_FAIL')
    } else {
      expect(candidate.attributes('disabled')).toBeUndefined()
      await candidate.trigger('click')
      expect(wrapper.get('[data-testid="inspection-candidate-item-0"]').attributes('data-decision')).toBe('confirmed')
      await wrapper.get('[data-testid="inspection-fault-type-select"]').setValue('LAMP_OUT')
      expect(submit.attributes('disabled')).toBeUndefined()
      await submit.trigger('click')
      await flushPromises()
      expect(calls.find(call => call.url === '/tickets/5/confirm')?.body).toMatchObject({ fault_type: 'LAMP_OUT', candidate_decisions: [{ evidence_id: 10, candidate_id: 'c1', decision: 'confirmed' }] })
      expect(router.currentRoute.value.path).toBe('/tickets/5')
    }
    wrapper.unmount()
  })

  it.each(['VISION_TIMEOUT', 'VISION_DISABLED', 'VISION_INFERENCE_FAILED'])('falls back to manual reporting on %s while retaining the photo', async code => {
    visionUnavailable = code
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 100, height: 100, close() {} }))
    const { wrapper } = await openInspection()
    await wrapper.get('[data-testid="inspection-pole-select"]').setValue('2')
    const input = wrapper.get('[data-testid="inspection-photo-input"]')
    const file = new File([new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10])], 'site.png', { type: 'image/png' })
    Object.defineProperty(input.element, 'files', { configurable: true, value: [file] })
    await input.trigger('change')
    await flushPromises()
    const analyze = wrapper.get('[data-testid="inspection-ai-analyze-btn"]')
    expect(analyze.attributes('disabled')).toBeUndefined()
    await analyze.trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="inspection-ai-status"]').text()).toContain(code)
    expect(wrapper.text()).toContain('当前：人工填报模式')
    expect(wrapper.text()).toContain('site.png')
    expect(wrapper.get('[data-testid="inspection-submit-btn"]').attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('requires a manual observation note for a flickering fault', async () => {
    const { wrapper } = await openInspection()
    await wrapper.get('[data-testid="inspection-manual-mode-toggle"]').trigger('click')
    await wrapper.get('[data-testid="inspection-pole-select"]').setValue('2')
    await wrapper.get('[data-testid="inspection-fault-type-select"]').setValue('FLICKERING')
    const submit = wrapper.get('[data-testid="inspection-submit-btn"]')
    expect(submit.attributes('disabled')).toBeDefined()
    expect(wrapper.text()).toContain('人工判定依据')
    await wrapper.get('[data-testid="inspection-manual-note-input"]').setValue('现场观察到闪烁')
    expect(submit.attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('rejects non-image attachments and disables analysis', async () => {
    const { wrapper } = await openInspection()
    await wrapper.get('[data-testid="inspection-pole-select"]').setValue('2')
    const input = wrapper.get('[data-testid="inspection-photo-input"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File(['hello'], 'not-image.txt', { type: 'text/plain' })] })
    await input.trigger('change')
    await flushPromises()
    expect(wrapper.get('[data-testid="inspection-photo-error"]').attributes('data-code')).toBe('UNSUPPORTED_IMAGE_FORMAT')
    expect(wrapper.get('[data-testid="inspection-ai-analyze-btn"]').attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })

  it('keeps the unsaved form when the user cancels navigation', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockRejectedValue('cancel')
    const { wrapper, router } = await openInspection()
    await wrapper.get('[data-testid="inspection-fault-desc-input"]').setValue('未提交的观察')
    await router.push('/tickets/5')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/inspection/new')
    expect((wrapper.get('[data-testid="inspection-fault-desc-input"]').element as HTMLTextAreaElement).value).toBe('未提交的观察')
    wrapper.unmount()
  })

  it('requires a point before allowing manual report submission', async () => {
    vi.spyOn(ElMessageBox, 'confirm').mockImplementation(() => Promise.resolve('confirm') as ReturnType<typeof ElMessageBox.confirm>)
    const { wrapper, router } = await openInspection()
    await wrapper.get('[data-testid="inspection-manual-mode-toggle"]').trigger('click')
    const submit = wrapper.get('[data-testid="inspection-submit-btn"]')
    expect(submit.attributes('disabled')).toBeDefined()
    await wrapper.get('[data-testid="inspection-pole-select"]').setValue('2')
    expect(submit.attributes('disabled')).toBeUndefined()
    await wrapper.get('[data-testid="inspection-fault-desc-input"]').setValue('灯具熄灭')
    await submit.trigger('click')
    await flushPromises()
    expect(calls.find(call => call.url === '/tickets')?.body).toMatchObject({ lighting_point_id: 2, fault_type: 'LAMP_OUT', description: '灯具熄灭' })
    expect(router.currentRoute.value.path).toBe('/tickets/5')
    wrapper.unmount()
  })

  it('keeps the manual draft after a duplicate response', async () => {
    ticketError = true
    vi.spyOn(ElMessageBox, 'confirm').mockImplementation(() => Promise.resolve('confirm') as ReturnType<typeof ElMessageBox.confirm>)
    const { wrapper, router } = await openInspection()
    await wrapper.get('[data-testid="inspection-manual-mode-toggle"]').trigger('click')
    await wrapper.get('[data-testid="inspection-pole-select"]').setValue('2')
    await wrapper.get('[data-testid="inspection-fault-desc-input"]').setValue('未修好')
    await wrapper.get('[data-testid="inspection-submit-btn"]').trigger('click')
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/inspection/new')
    expect((wrapper.get('[data-testid="inspection-fault-desc-input"]').element as HTMLTextAreaElement).value).toBe('未修好')
    wrapper.unmount()
  })
})
