import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ArcoVue, { Message } from '@arco-design/web-vue'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import AccessibleModal from '@/components/AccessibleModal.vue'
import FacilityAssetAdminView from '@/views/admin/FacilityAssetAdminView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useMetadataStore } from '@/stores/metadata'

const originalAdapter = apiClient.defaults.adapter
let writes: Array<{ method: string | undefined, url: string | undefined, body: unknown }>
let queries: Array<Record<string, unknown>>
const asset = { id: 4, asset_code: 'A-4', lighting_point_id: 2, asset_type: 'LUMINAIRE', name: '旧灯', model_spec: null, rated_power_w: 80, importance: 'NORMAL', status: 'IN_SERVICE', installed_at: null, description: null, created_at: '2026-01-01' }
enableAutoUnmount(afterEach)
beforeEach(() => {
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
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
afterEach(() => { apiClient.defaults.adapter = originalAdapter; vi.restoreAllMocks(); vi.unstubAllGlobals() })

async function openAssets() {
  const wrapper = mount(FacilityAssetAdminView, { attachTo: document.body, global: { plugins: [pinia, ArcoVue], stubs: { transition: false } } })
  await flushPromises()
  return wrapper
}

function field(wrapper: ReturnType<typeof mount>, name: string, dialog = false) {
  const scope = dialog ? wrapper.get('.dialog-grid') : wrapper.get('.filter-row')
  const label = scope.findAll('label').find(item => item.find('span, div').exists() && item.get('span, div').text() === name)
  expect(label).toBeDefined()
  return label!
}

async function choose(wrapper: ReturnType<typeof mount>, name: string, option: string, dialog = false) {
  const label = field(wrapper, name, dialog)
  await label.get('.arco-select').trigger('click')
  await flushPromises()
  const item = Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option')).find(el => el.textContent?.trim() === option && !el.closest('[style*="display: none"]'))
  expect(item).toBeDefined()
  if (dialog) expect(wrapper.get('[role="dialog"]').element.contains(item!)).toBe(true)
  item!.click()
  await flushPromises()
  expect(label.text()).toContain(option)
}

describe('facility asset administration', () => {
  it('retains the edited form and visible dialog after a rejected update', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      if (config.method === 'patch') {
        const response: AxiosResponse = { data: { error: { code: 'ASSET_CONFLICT', message: '资产冲突' } }, status: 409, statusText: 'Conflict', headers: new AxiosHeaders(), config }
        throw new AxiosError('conflict', undefined, config, undefined, response)
      }
      return next(config)
    }
    const wrapper = await openAssets()
    await wrapper.get('[data-testid="asset-row-4"] button').trigger('click')
    const input = wrapper.get('input[placeholder="如 150W LED 灯具"]')
    await input.setValue('待保存资产')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    const modal = wrapper.findComponent(AccessibleModal)
    expect(modal.props('visible')).toBe(true)
    expect(modal.emitted('update:visible') ?? []).not.toContainEqual([false])
    expect((input.element as HTMLInputElement).value).toBe('待保存资产')
    wrapper.unmount()
  })

  it('associates filter and editor labels with the focusable inputs', async () => {
    const wrapper = await openAssets()
    for (const name of ['照明点位', '资产类型', '资产重要度']) {
      const label = field(wrapper, name)
      const input = label.get('input').element as HTMLInputElement
      expect(Array.from(input.labels ?? [])).toContain(label.element)
    }
    await wrapper.get('[data-testid="asset-row-4"] button').trigger('click')
    for (const name of ['所属照明点位', '资产类型', '重要度（分级关键输入）', '资产状态']) {
      const label = field(wrapper, name, true)
      expect(Array.from((label.get('input').element as HTMLInputElement).labels ?? [])).toContain(label.element)
    }
    wrapper.unmount()
  })

  it('requests exactly the selected remote page', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/facility-assets' && config.method === 'get') response.data.total = 41
      return response
    }
    const wrapper = await openAssets()
    const requests = queries.length
    await wrapper.findAll('li.arco-pagination-item').find(item => item.text() === '2')!.trigger('click')
    await flushPromises()
    expect(queries).toHaveLength(requests + 1)
    expect(queries.at(-1)).toMatchObject({ page: 2 })
    wrapper.unmount()
  })

  it('keeps the displayed page and rows when a page request fails, then retries it', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let fail = true
    apiClient.defaults.adapter = async config => {
      if (config.url === '/facility-assets' && config.params.page === 2 && fail) {
        fail = false
        throw new AxiosError('network error', 'ERR_NETWORK', config)
      }
      const response = await next(config)
      if (config.url === '/facility-assets') {
        response.data.total = 41
        response.data.items = config.params.page === 2 ? [{ ...asset, id: 5, name: '第二页' }] : [asset]
      }
      return response
    }
    const wrapper = await openAssets()
    const pageItem = (number: string) => wrapper.findAll('li.arco-pagination-item').find(item => item.text() === number)!
    await pageItem('2').trigger('click')
    await flushPromises()
    expect(pageItem('1').classes()).toContain('arco-pagination-item-active')
    expect(wrapper.find('[data-testid="asset-row-4"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="asset-row-5"]').exists()).toBe(false)
    await pageItem('2').trigger('click')
    await flushPromises()
    expect(pageItem('2').classes()).toContain('arco-pagination-item-active')
    expect(wrapper.find('[data-testid="asset-row-5"]').exists()).toBe(true)
    expect(queries.at(-1)).toMatchObject({ page: 2 })
  })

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
    await choose(wrapper, '照明点位', 'P-2 · 路口灯')
    await choose(wrapper, '资产类型', '线缆')
    await choose(wrapper, '资产重要度', '重要 (HIGH)')
    await wrapper.findAll('button').find(button => button.text() === '查询')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ lighting_point_id: 2, asset_type: 'CABLE', importance: 'HIGH', page: 1 })
    for (const label of ['照明点位', '资产类型', '资产重要度']) await field(wrapper, label).get('.arco-select-view-clear-btn').trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '查询')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ lighting_point_id: undefined, asset_type: undefined, importance: undefined, page: 1 })
    await wrapper.findAll('button').find(button => button.text() === '重置')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ lighting_point_id: undefined, asset_type: undefined, importance: undefined, page: 1 })
    wrapper.unmount()
  })

  it('updates asset type, importance and status together with its details', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let savedAsset = { ...asset }
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.method === 'patch' && config.url === '/facility-assets/4') {
        const body = typeof config.data === 'string' ? JSON.parse(config.data) : config.data
        savedAsset = { ...savedAsset, ...body }
      }
      if (config.method === 'get' && config.url === '/facility-assets') response.data.items = [savedAsset]
      return response
    }
    const wrapper = await openAssets()
    const initialQueries = queries.length
    await wrapper.get('[data-testid="asset-row-4"] button').trigger('click')
    await choose(wrapper, '资产类型', '线缆', true)
    await choose(wrapper, '重要度（分级关键输入）', '重要 (HIGH)', true)
    await choose(wrapper, '资产状态', '故障中', true)
    await wrapper.get('input[placeholder="如 LED-150W-4000K"]').setValue('型号X')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'patch', url: '/facility-assets/4', body: { asset_type: 'CABLE', importance: 'HIGH', status: 'FAULTY', model_spec: '型号X' } })
    expect(queries).toHaveLength(initialQueries + 1)
    const row = wrapper.get('[data-testid="asset-row-4"]')
    expect(row.text()).toContain('线缆')
    expect(row.text()).toContain('重要 (HIGH)')
    expect(row.text()).toContain('故障中')
    expect(row.text()).toContain('型号X')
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
    const warning = vi.spyOn(Message, 'warning')
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let createdAsset: typeof asset | undefined
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.method === 'post' && config.url === '/facility-assets') {
        const body = typeof config.data === 'string' ? JSON.parse(config.data) : config.data
        createdAsset = { ...asset, ...body, id: 5 }
      }
      if (config.method === 'get' && config.url === '/facility-assets' && createdAsset) {
        response.data.items = [asset, createdAsset]
        response.data.total = 2
      }
      return response
    }
    const wrapper = await openAssets()
    const initialQueries = queries.length
    await wrapper.findAll('button').find(button => button.text() === '新增资产')!.trigger('click')
    const save = wrapper.findAll('button').find(button => button.text() === '保存')!
    await save.trigger('click')
    expect(writes).toHaveLength(0)
    expect(warning).toHaveBeenLastCalledWith('资产名称必填')
    await wrapper.get('input[placeholder="如 150W LED 灯具"]').setValue('新灯')
    await wrapper.get('input[placeholder="如 ASSET-LED-001"]').setValue('A-5')
    expect(field(wrapper, '所属照明点位', true).text()).toContain('P-2 · 路口灯')
    await wrapper.get('input[type="number"]').setValue('-1')
    await save.trigger('click')
    expect(writes).toHaveLength(0)
    expect(warning).toHaveBeenLastCalledWith('额定功率须为非负数')
    await wrapper.get('input[type="number"]').setValue('120')
    await wrapper.get('input[type="date"]').setValue('2026-01-23')
    await save.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'post', url: '/facility-assets', body: { asset_code: 'A-5', lighting_point_id: 2, name: '新灯', rated_power_w: 120, installed_at: '2026-01-23' } })
    expect(queries).toHaveLength(initialQueries + 1)
    const row = wrapper.get('[data-testid="asset-row-5"]')
    expect(row.text()).toContain('A-5')
    expect(row.text()).toContain('新灯')
    expect(row.text()).toContain('120 W')
    wrapper.unmount()
  })

  it('edits the name while keeping the asset code and point immutable', async () => {
    const wrapper = await openAssets()
    await wrapper.get('[data-testid="asset-row-4"] button').trigger('click')
    expect(wrapper.get('input[placeholder="如 ASSET-LED-001"]').attributes('disabled')).toBeDefined()
    expect(field(wrapper, '所属照明点位', true).get('input').attributes('disabled')).toBeDefined()
    await wrapper.get('input[placeholder="如 150W LED 灯具"]').setValue('修复灯具')
    await wrapper.get('input[type="number"]').setValue('')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'patch', url: '/facility-assets/4', body: { name: '修复灯具', rated_power_w: null } })
    expect(writes[0].body).not.toHaveProperty('lighting_point_id')
    wrapper.unmount()
  })
})
