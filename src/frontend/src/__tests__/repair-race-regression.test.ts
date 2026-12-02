import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ArcoVue from '@arco-design/web-vue'
import { flushPromises, mount } from '@vue/test-utils'
import { AxiosHeaders, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import RepairDetailView from '@/views/repair/RepairDetailView.vue'
import { apiClient } from '@/shared/api'
import { validateStaticImageFiles, type UploadValidationResult } from '@/shared/upload'
import { pinia } from '@/stores/pinia'
import { useDispatchesStore } from '@/stores/dispatches'
import type { DispatchRecordOut } from '@/shared/types'

vi.mock('@/shared/upload', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/shared/upload')>(),
  validateStaticImageFiles: vi.fn(),
}))

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((done) => { resolve = done })
  return { promise, resolve }
}

function response(config: InternalAxiosRequestConfig, data: unknown): AxiosResponse {
  return { config, data, status: 200, statusText: 'OK', headers: new AxiosHeaders() }
}

const previousAdapter = apiClient.defaults.adapter
const dispatches = [
  { id: 1, ticket_id: 11, status: 'ACCEPTED', region_id: 1, ticket_no: 'T-11' },
  { id: 2, ticket_id: 22, status: 'ACCEPTED', region_id: 1, ticket_no: 'T-22' },
] as DispatchRecordOut[]

beforeEach(() => {
  vi.clearAllMocks()
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  useDispatchesStore(pinia).myDispatches = [...dispatches]
  vi.mocked(validateStaticImageFiles).mockResolvedValue({ valid: true })
})

afterEach(() => {
  apiClient.defaults.adapter = previousAdapter
  useDispatchesStore(pinia).myDispatches = []
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

async function openDetail() {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/repairs/:dispatchId', component: RepairDetailView },
  ] })
  await router.push('/repairs/1')
  await router.isReady()
  const wrapper = mount(RepairDetailView, { global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
  return { wrapper, router }
}

function ordinaryAdapter(config: InternalAxiosRequestConfig) {
  if (config.url === '/health') return response(config, { upload_limits: { max_files: 2, max_file_bytes: 100, ai_request_timeout_ms: 1000 } })
  if (config.url === '/tickets/11') return response(config, { id: 11, title: '旧工单', evidences: [] })
  if (config.url === '/tickets/22') return response(config, { id: 22, title: '新工单', evidences: [] })
  if (config.url === '/repair-processes') return response(config, { items: [] })
  throw new Error(`unexpected request: ${config.url}`)
}

describe('repair detail context regression', () => {
  it('blocks file selection while limits load or fail and enables it after retry', async () => {
    const health = deferred<AxiosResponse>()
    let attempts = 0
    let healthConfig: InternalAxiosRequestConfig | undefined
    apiClient.defaults.adapter = config => {
      if (config.url === '/health' && ++attempts === 1) {
        healthConfig = config
        return health.promise
      }
      return Promise.resolve(ordinaryAdapter(config))
    }
    const { wrapper } = await openDetail()
    await flushPromises()
    expect(wrapper.get('input[type="file"]').attributes('disabled')).toBeDefined()
    expect(healthConfig).toBeDefined()
    health.resolve(response(healthConfig!, {}))
    await flushPromises()
    expect(wrapper.text()).toContain('照片上传限制加载失败')
    expect(wrapper.get('input[type="file"]').attributes('disabled')).toBeDefined()
    await wrapper.findAll('button').find(button => button.text() === '重试')!.trigger('click')
    await flushPromises()
    expect(wrapper.get('input[type="file"]').attributes('disabled')).toBeUndefined()
    expect(wrapper.text()).toContain('最多 2 张')
    wrapper.unmount()
  })

  it('applies health limits to the combined selection before image validation', async () => {
    apiClient.defaults.adapter = async config => ordinaryAdapter(config)
    const { wrapper } = await openDetail()
    await flushPromises()
    const input = wrapper.get('input[type="file"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File(['x'], 'one.png', { type: 'image/png' })] })
    await input.trigger('change')
    await flushPromises()
    expect(wrapper.text()).toContain('one.png')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File(['x'], 'two.png'), new File(['x'], 'three.png')] })
    await input.trigger('change')
    expect(wrapper.text()).toContain('最多上传 2 张照片')
    expect(validateStaticImageFiles).toHaveBeenCalledTimes(1)
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File([new Uint8Array(101)], 'large.png')] })
    await input.trigger('change')
    expect(wrapper.text()).toContain('large.png 超过单张')
    expect(validateStaticImageFiles).toHaveBeenCalledTimes(1)
    wrapper.unmount()
  })

  it('ignores a late ticket response after navigating to another dispatch', async () => {
    const old = deferred<AxiosResponse>()
    let oldConfig: InternalAxiosRequestConfig | undefined
    apiClient.defaults.adapter = config => {
      if (config.url === '/tickets/11') {
        oldConfig = config
        return old.promise
      }
      return Promise.resolve(ordinaryAdapter(config))
    }
    const { wrapper, router } = await openDetail()
    await flushPromises()
    expect(oldConfig).toBeDefined()
    await router.push('/repairs/2')
    await flushPromises()
    expect(wrapper.text()).toContain('新工单')
    old.resolve(response(oldConfig!, { id: 11, title: '旧工单', evidences: [] }))
    await flushPromises()
    expect(wrapper.text()).toContain('新工单')
    expect(wrapper.text()).not.toContain('旧工单')
    expect(wrapper.text()).toContain('派工单 #2')
    wrapper.unmount()
  })

  it('rejects a manual material code that collides with an automatic code', async () => {
    apiClient.defaults.adapter = async config => ordinaryAdapter(config)
    const { wrapper } = await openDetail()
    await flushPromises()
    await wrapper.get('[data-testid="repair-arrival-checkin-btn"]').trigger('click')
    await wrapper.get('[data-testid="repair-safety-checkbox"] input').setValue(true)
    for (const id of ['power-isolated', 'voltage-verified-zero', 'insulation-intact', 'grounding-connected', 'ppe-worn']) {
      await wrapper.get(`[data-testid="repair-safety-item-${id}"] input`).setValue(true)
    }
    await wrapper.get('[data-testid="repair-safety-note-input"]').setValue('断电验电完成')
    await wrapper.get('[data-testid="repair-process-note-input"]').setValue('更换灯具')
    for (let i = 0; i < 2; i++) {
      await wrapper.get('[data-testid="repair-material-add-btn"]').trigger('click')
      await wrapper.get(`[data-testid="repair-material-name-${i}"]`).setValue('灯具')
    }
    await wrapper.get('[data-testid="repair-material-code-1"]').setValue('MAT-1')
    expect(wrapper.text()).toContain('耗材编码（包括自动生成编码）不能重复')
    expect(wrapper.get('[data-testid="repair-complete-submit-btn"]').attributes('disabled')).toBeDefined()
    await wrapper.get('[data-testid="repair-material-code-1"]').setValue('MAT-X')
    expect(wrapper.text()).not.toContain('耗材编码（包括自动生成编码）不能重复')
    expect(wrapper.get('[data-testid="repair-complete-submit-btn"]').attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it('does not carry a delayed file validation into another dispatch', async () => {
    apiClient.defaults.adapter = async config => ordinaryAdapter(config)
    const validation = deferred<UploadValidationResult>()
    vi.mocked(validateStaticImageFiles).mockReturnValueOnce(validation.promise)
    const { wrapper, router } = await openDetail()
    await flushPromises()
    const input = wrapper.get('input[type="file"]')
    Object.defineProperty(input.element, 'files', { configurable: true, value: [new File(['image'], 'old-photo.png', { type: 'image/png' })] })
    await input.trigger('change')
    expect(validateStaticImageFiles).toHaveBeenCalledOnce()
    await router.push('/repairs/2')
    await flushPromises()
    validation.resolve({ valid: true })
    await flushPromises()
    expect(wrapper.text()).toContain('新工单')
    expect(wrapper.text()).not.toContain('old-photo.png')
    expect(wrapper.text()).not.toContain('上传维修照片 (1 张)')
    wrapper.unmount()
  })
})
