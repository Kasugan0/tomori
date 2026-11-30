import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import LightingPointAdminView from '@/views/admin/LightingPointAdminView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useMetadataStore } from '@/stores/metadata'

const originalAdapter = apiClient.defaults.adapter
let failUpdate = false
let rejectHeight = false
let writes: Array<{ method: string | undefined, url: string | undefined, body: unknown }>
let queries: Array<Record<string, unknown>>
const point = { id: 2, point_code: 'P-2', name: '路口灯', road_name: '东路', region_id: 1, road_level: 'BRANCH', longitude: 114.3, latitude: 30.5, install_height_m: 8, lamp_count: 1, power_supply_type: 'GRID', status: 'IN_SERVICE', description: null, created_at: '2026-01-01' }
beforeEach(() => {
  writes = []
  queries = []
  failUpdate = false
  rejectHeight = false
  useMetadataStore(pinia).regions = []
  apiClient.defaults.adapter = async config => {
    if (config.url === '/lighting-points' && config.method === 'get') queries.push({ ...config.params })
    if (config.method !== 'get') writes.push({ method: config.method, url: config.url, body: typeof config.data === 'string' ? JSON.parse(config.data) : config.data })
    if (config.method === 'patch' && rejectHeight) {
      const response: AxiosResponse = { data: { error: { code: 'VALIDATION_ERROR', message: '安装高度必须大于0且不超过999.99' } }, status: 422, statusText: 'Invalid', headers: new AxiosHeaders(), config }
      throw new AxiosError('invalid', undefined, config, undefined, response)
    }
    if (config.method === 'patch' && failUpdate) {
      const response: AxiosResponse = { data: { error: { code: 'POINT_HAS_ACTIVE_TICKET', message: '存在活跃工单' } }, status: 422, statusText: 'Invalid', headers: new AxiosHeaders(), config }
      throw new AxiosError('invalid', undefined, config, undefined, response)
    }
    const data = config.url === '/regions' ? [{ id: 1, name: '东区', is_active: true }] : config.method === 'get' ? { items: [point], total: 1, page: 1, page_size: 20 } : point
    return { data, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
})
afterEach(() => { apiClient.defaults.adapter = originalAdapter })

async function openPoints() {
  const wrapper = mount(LightingPointAdminView, { global: { plugins: [pinia], stubs: {
    ElSelect: { props: ['modelValue', 'disabled'], emits: ['update:modelValue'], template: '<select :value="modelValue" :disabled="disabled" @change="e => { const v = e.target.value; $emit(\u0027update:modelValue\u0027, v !== \u0027\u0027 && !isNaN(Number(v)) ? Number(v) : v) }"><slot /></select>' }, ElOption: { props: ['value', 'label'], template: '<option :value="value">{{ label }}</option>' }, ElTag: { template: '<span><slot /></span>' }, ElPagination: true,
    ElAlert: { props: ['title'], template: '<div>{{ title }}<slot /></div>' },
    ElDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>' },
  } } })
  await flushPromises()
  return wrapper
}

describe('lighting point administration', () => {
  it('preserves an unspecified mounting height when editing a suspended point', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/lighting-points' && config.method === 'get') response.data.items = [{ ...point, install_height_m: null, status: 'SUSPENDED' }]
      return response
    }
    const wrapper = await openPoints()
    const row = wrapper.get('[data-testid="point-row-P-2"]')
    expect(row.text()).toContain('暂停')
    await row.get('button').trigger('click')
    expect((wrapper.get('input[type="number"][step="0.1"]').element as HTMLInputElement).value).toBe('')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'patch', url: '/lighting-points/2', body: { install_height_m: null, status: 'SUSPENDED' } })
    wrapper.unmount()
  })

  it('updates road classification, lamp count and point status', async () => {
    const wrapper = await openPoints()
    await wrapper.get('[data-testid="point-row-P-2"] button').trigger('click')
    await wrapper.get('select[aria-label="道路等级（故障分级关键输入）"]').setValue('MAIN')
    await wrapper.get('.dialog-grid select[aria-label="点位状态"]').setValue('SUSPENDED')
    await wrapper.get('input[type="number"][min="1"]').setValue('2')
    await wrapper.get('select[aria-label="供电方式（纯属性，无控制能力）"]').setValue('SOLAR')
    const coordinates = wrapper.findAll('input[type="number"][step="0.0000001"]')
    await coordinates[0].setValue('114.31')
    await coordinates[1].setValue('30.51')
    await wrapper.get('.dialog-grid textarea').setValue('重新核验位置')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'patch', url: '/lighting-points/2', body: { road_level: 'MAIN', status: 'SUSPENDED', lamp_count: 2, power_supply_type: 'SOLAR', longitude: 114.31, latitude: 30.51, description: '重新核验位置' } })
    wrapper.unmount()
  })

  it('searches by a trimmed keyword and resets the query', async () => {
    const wrapper = await openPoints()
    await wrapper.get('input[placeholder="点位编码 / 名称 / 道路"]').setValue(' 东路 ')
    await wrapper.get('select[aria-label="区域范围"]').setValue('1')
    await wrapper.get('select[aria-label="点位状态"]').setValue('SUSPENDED')
    await wrapper.findAll('button').find(button => button.text() === '查询')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ keyword: '东路', region_id: 1, status: 'SUSPENDED', page: 1 })
    await wrapper.findAll('button').find(button => button.text() === '重置')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ keyword: undefined, page: 1 })
    wrapper.unmount()
  })

  it.each([['', null], ['0.1', 0.1], ['999.99', 999.99]] as const)('sends optional height %s as %s', async (input, expected) => {
    const wrapper = await openPoints()
    await wrapper.get('[data-testid="point-row-P-2"] button').trigger('click')
    await wrapper.get('input[type="number"][step="0.1"]').setValue(input)
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'patch', url: '/lighting-points/2', body: { install_height_m: expected } })
    wrapper.unmount()
  })

  it.each([['0', 0], ['1000', 1000], ['-1', -1]] as const)('preserves height %s when the server rejects it', async (input, expected) => {
    rejectHeight = true
    const wrapper = await openPoints()
    await wrapper.get('[data-testid="point-row-P-2"] button').trigger('click')
    await wrapper.get('input[type="number"][step="0.1"]').setValue(input)
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'patch', url: '/lighting-points/2', body: { install_height_m: expected } })
    expect(wrapper.text()).toContain('安装高度必须大于0且不超过999.99')
    expect((wrapper.get('input[type="number"][step="0.1"]').element as HTMLInputElement).value).toBe(input)
    wrapper.unmount()
  })

  it('validates required fields and saves a numeric installation height', async () => {
    const wrapper = await openPoints()
    await wrapper.findAll('button').find(button => button.text() === '新增照明点位')!.trigger('click')
    const save = wrapper.findAll('button').find(button => button.text() === '保存')!
    await save.trigger('click')
    expect(writes).toHaveLength(0)
    await wrapper.get('input[placeholder="如 SL-WH-HGY-00187"]').setValue('P-3')
    await wrapper.get('input[placeholder="如 雄楚大道 K3+250 左侧第 7 杆"]').setValue('新灯杆')
    await wrapper.get('input[placeholder="如 雄楚大道"]').setValue('东路')
    await wrapper.get('input[type="number"][step="0.1"]').setValue('9.5')
    await save.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'post', url: '/lighting-points', body: { point_code: 'P-3', name: '新灯杆', region_id: 1, install_height_m: 9.5 } })
    wrapper.unmount()
  })

  it('keeps the editor open when active tickets prevent a point update', async () => {
    failUpdate = true
    const wrapper = await openPoints()
    await wrapper.get('[data-testid="point-row-P-2"] button').trigger('click')
    expect(wrapper.get('input[placeholder="如 SL-WH-HGY-00187"]').attributes('disabled')).toBeDefined()
    await wrapper.get('input[placeholder="如 雄楚大道 K3+250 左侧第 7 杆"]').setValue('修改后')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('该点位存在活跃故障工单')
    expect((wrapper.get('input[placeholder="如 雄楚大道 K3+250 左侧第 7 杆"]').element as HTMLInputElement).value).toBe('修改后')
    wrapper.unmount()
  })
})
