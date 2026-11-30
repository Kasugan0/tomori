import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { AxiosHeaders } from 'axios'
import FacilityAssetAdminView from '@/views/admin/FacilityAssetAdminView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useMetadataStore } from '@/stores/metadata'

const originalAdapter = apiClient.defaults.adapter
let writes: Array<{ method: string | undefined, url: string | undefined, body: unknown }>
let queries: Array<Record<string, unknown>>
const asset = { id: 4, asset_code: 'A-4', lighting_point_id: 2, asset_type: 'LUMINAIRE', name: '旧灯', model_spec: null, rated_power_w: 80, importance: 'NORMAL', status: 'IN_SERVICE', installed_at: null, description: null, created_at: '2026-01-01' }
beforeEach(() => {
  writes = []
  queries = []
  useMetadataStore(pinia).points = []
  apiClient.defaults.adapter = async config => {
    if (config.method === 'get' && config.url === '/facility-assets') queries.push({ ...config.params })
    if (config.method !== 'get') writes.push({ method: config.method, url: config.url, body: typeof config.data === 'string' ? JSON.parse(config.data) : config.data })
    const items = config.url === '/lighting-points' ? [{ id: 2, point_code: 'P-2', name: '路口灯' }] : [asset]
    return { data: config.method === 'get' ? { items, total: 1, page: 1, page_size: 100 } : asset, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
})
afterEach(() => { apiClient.defaults.adapter = originalAdapter })

async function openAssets() {
  const wrapper = mount(FacilityAssetAdminView, { global: { plugins: [pinia], stubs: {
    ElSelect: { props: ['disabled', 'modelValue'], emits: ['update:modelValue'], template: '<select :disabled="disabled" :value="modelValue" @change="e => { const v = e.target.value; $emit(\u0027update:modelValue\u0027, v !== \u0027\u0027 && !isNaN(Number(v)) ? Number(v) : v) }"><slot /></select>' }, ElOption: { props: ['value', 'label'], template: '<option :value="value">{{ label }}</option>' }, ElTag: { template: '<span><slot /></span>' }, ElPagination: true, ElAlert: true,
    ElDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>' },
  } } })
  await flushPromises()
  return wrapper
}

describe('facility asset administration', () => {
  it('retains an unspecified rated power when an asset is edited', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/facility-assets' && config.method === 'get') response.data.items = [{ ...asset, rated_power_w: null }]
      return response
    }
    const wrapper = await openAssets()
    await wrapper.get('[data-testid="asset-row-4"] button').trigger('click')
    expect((wrapper.get('input[type="number"]').element as HTMLInputElement).value).toBe('')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'patch', url: '/facility-assets/4', body: { rated_power_w: null } })
    wrapper.unmount()
  })

  it('searches assets by point, type and importance, then resets the filters', async () => {
    const wrapper = await openAssets()
    await wrapper.get('select[aria-label="照明点位"]').setValue('2')
    await wrapper.get('select[aria-label="资产类型"]').setValue('CABLE')
    await wrapper.get('select[aria-label="资产重要度"]').setValue('HIGH')
    await wrapper.findAll('button').find(button => button.text() === '查询')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ lighting_point_id: 2, asset_type: 'CABLE', importance: 'HIGH', page: 1 })
    await wrapper.findAll('button').find(button => button.text() === '重置')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ lighting_point_id: undefined, asset_type: undefined, importance: undefined, page: 1 })
    wrapper.unmount()
  })

  it('updates asset type, importance and status together with its details', async () => {
    const wrapper = await openAssets()
    await wrapper.get('[data-testid="asset-row-4"] button').trigger('click')
    await wrapper.get('.dialog-grid select[aria-label="资产类型"]').setValue('CABLE')
    await wrapper.get('.dialog-grid select[aria-label="重要度（分级关键输入）"]').setValue('HIGH')
    await wrapper.get('.dialog-grid select[aria-label="资产状态"]').setValue('FAULTY')
    await wrapper.get('input[placeholder="如 LED-150W-4000K"]').setValue('型号X')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'patch', url: '/facility-assets/4', body: { asset_type: 'CABLE', importance: 'HIGH', status: 'FAULTY', model_spec: '型号X' } })
    wrapper.unmount()
  })

  it.each([['0', 0], ['12.5', 12.5], ['', null]] as const)('sends power %s as %s', async (input, expected) => {
    const wrapper = await openAssets()
    await wrapper.get('[data-testid="asset-row-4"] button').trigger('click')
    await wrapper.get('input[type="number"]').setValue(input)
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'patch', url: '/facility-assets/4', body: { rated_power_w: expected } })
    wrapper.unmount()
  })

  it('validates required fields and non-negative power before creation', async () => {
    const wrapper = await openAssets()
    await wrapper.findAll('button').find(button => button.text() === '新增资产')!.trigger('click')
    const save = wrapper.findAll('button').find(button => button.text() === '保存')!
    await save.trigger('click')
    expect(writes).toHaveLength(0)
    await wrapper.get('input[placeholder="如 150W LED 灯具"]').setValue('新灯')
    await wrapper.get('input[type="number"]').setValue('-1')
    await save.trigger('click')
    expect(writes).toHaveLength(0)
    await wrapper.get('input[type="number"]').setValue('120')
    await wrapper.get('input[placeholder="如 ASSET-LED-001"]').setValue('A-5')
    await save.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'post', url: '/facility-assets', body: { asset_code: 'A-5', lighting_point_id: 2, name: '新灯', rated_power_w: 120 } })
    wrapper.unmount()
  })

  it('edits the name while keeping the asset code and point immutable', async () => {
    const wrapper = await openAssets()
    await wrapper.get('[data-testid="asset-row-4"] button').trigger('click')
    expect(wrapper.get('input[placeholder="如 ASSET-LED-001"]').attributes('disabled')).toBeDefined()
    expect(wrapper.get('select[aria-label="所属照明点位"]').attributes('disabled')).toBeDefined()
    await wrapper.get('input[placeholder="如 150W LED 灯具"]').setValue('修复灯具')
    await wrapper.get('input[type="number"]').setValue('')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'patch', url: '/facility-assets/4', body: { name: '修复灯具', rated_power_w: null } })
    expect(writes[0].body).not.toHaveProperty('lighting_point_id')
    wrapper.unmount()
  })
})
