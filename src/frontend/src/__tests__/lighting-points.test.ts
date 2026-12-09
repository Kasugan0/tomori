import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ArcoVue from '@arco-design/web-vue'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import LightingPointAdminView from '@/views/admin/LightingPointAdminView.vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useMetadataStore } from '@/stores/metadata'

const originalAdapter = apiClient.defaults.adapter
let failUpdate = false
let rejectHeight = false
let writes: Array<{ method: string | undefined, url: string | undefined, body: unknown }>
let queries: Array<Record<string, unknown>>
const point = { id: 2, point_code: 'P-2', pole_number: 'G-2' as string | null, name: '路口灯', road_name: '东路', region_id: 1, road_level: 'BRANCH', longitude: 114.3, latitude: 30.5, install_height_m: 8, lamp_count: 1, power_supply_type: 'GRID', status: 'IN_SERVICE', description: null, created_at: '2026-01-01' }
enableAutoUnmount(afterEach)
beforeEach(() => {
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
  writes = []
  queries = []
  failUpdate = false
  rejectHeight = false
  useMetadataStore(pinia).regions = []
  let points = [{ ...point }]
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
    const body = typeof config.data === 'string' ? JSON.parse(config.data) as Partial<typeof point> : config.data as Partial<typeof point>
    if (config.method === 'patch' && config.url === '/lighting-points/2') points = points.map(item => item.id === 2 ? { ...item, ...body } : item)
    if (config.method === 'post' && config.url === '/lighting-points') points = [...points, { ...point, ...body, id: 3 }]
    const data = config.url === '/regions' ? [{ id: 1, name: '东区', is_active: true }, { id: 2, name: '西区', is_active: true }] : config.method === 'get' ? { items: points, total: points.length, page: 1, page_size: 20 } : points.at(-1)
    return { data, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
})
afterEach(() => { apiClient.defaults.adapter = originalAdapter; vi.restoreAllMocks(); vi.unstubAllGlobals() })

async function openPoints() {
  const wrapper = mount(LightingPointAdminView, { attachTo: document.body, global: { plugins: [pinia, ArcoVue], stubs: { transition: false } } })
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

describe('lighting point administration', () => {
  it('blocks Escape, backdrop and duplicate saves during a pending update', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let rejectUpdate!: (error: Error) => void
    apiClient.defaults.adapter = config => {
      if (config.method !== 'patch') return next(config)
      writes.push({ method: config.method, url: config.url, body: typeof config.data === 'string' ? JSON.parse(config.data) : config.data })
      return new Promise((_resolve, reject) => { rejectUpdate = reject })
    }
    const wrapper = await openPoints()
    await wrapper.get('[data-testid="point-row-P-2"] button').trigger('click')
    const dialog = wrapper.get('[role="dialog"]')
    const modal = wrapper.findComponent(AccessibleModal)
    const save = dialog.findAll('button').find(button => button.text() === '保存')!
    await save.trigger('click')
    expect(save.attributes('disabled')).toBeDefined()
    expect(dialog.findAll('button').find(button => button.text() === '取消')!.attributes('disabled')).toBeDefined()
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
    await save.trigger('click')
    expect(writes).toHaveLength(1)
    rejectUpdate(new Error('update failed'))
    await flushPromises()
    expect(modal.props('visible')).toBe(true)
    wrapper.unmount()
  })

  it('associates filter labels with the focusable select inputs', async () => {
    const wrapper = await openPoints()
    for (const name of ['区域范围', '点位状态']) {
      const label = field(wrapper, name)
      expect(Array.from((label.get('input').element as HTMLInputElement).labels ?? [])).toContain(label.element)
    }
    await wrapper.get('[data-testid="point-row-P-2"] button').trigger('click')
    for (const name of ['所属区域', '道路等级（故障分级关键输入）', '点位状态']) {
      const label = field(wrapper, name, true)
      expect(Array.from((label.get('input').element as HTMLInputElement).labels ?? [])).toContain(label.element)
    }
    wrapper.unmount()
  })

  it('loads a selected remote page exactly once', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/lighting-points' && config.method === 'get') response.data.total = 41
      return response
    }
    const wrapper = await openPoints()
    const prior = queries.length
    await wrapper.findAll('li.arco-pagination-item').find(item => item.text() === '2')!.trigger('click')
    await flushPromises()
    expect(queries).toHaveLength(prior + 1)
    expect(queries.at(-1)).toMatchObject({ page: 2 })
    wrapper.unmount()
  })

  it('keeps the displayed page and rows together when a page request fails, then allows retry', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let fail = true
    apiClient.defaults.adapter = async config => {
      if (config.url === '/lighting-points' && config.method === 'get' && config.params.page === 2 && fail) {
        queries.push({ ...config.params })
        const response: AxiosResponse = { data: { error: { code: 'INTERNAL_ERROR', message: '分页失败' } }, status: 500, statusText: 'Error', headers: new AxiosHeaders(), config }
        throw new AxiosError('failed', undefined, config, undefined, response)
      }
      const response = await next(config)
      if (config.url === '/lighting-points' && config.method === 'get') {
        response.data.total = 41
        if (config.params.page === 2) response.data.items = [{ ...point, id: 3, point_code: 'P-3' }]
      }
      return response
    }
    const wrapper = await openPoints()
    const pageItem = (number: string) => wrapper.findAll('li.arco-pagination-item').find(item => item.text() === number)!
    await pageItem('2').trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ page: 2 })
    expect(pageItem('1').classes()).toContain('arco-pagination-item-active')
    expect(wrapper.find('[data-testid="point-row-P-2"]').exists()).toBe(true)
    expect(wrapper.find('[data-testid="point-row-P-3"]').exists()).toBe(false)
    fail = false
    await pageItem('2').trigger('click')
    await flushPromises()
    expect(pageItem('2').classes()).toContain('arco-pagination-item-active')
    expect(wrapper.find('[data-testid="point-row-P-2"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="point-row-P-3"]').exists()).toBe(true)
    wrapper.unmount()
  })

  it.each([['灯头数量', ''], ['灯头数量', '1.5'], ['经度', ''], ['纬度', '']] as const)('does not save invalid %s value %s', async (name, value) => {
    const wrapper = await openPoints()
    await wrapper.get('[data-testid="point-row-P-2"] button').trigger('click')
    const input = field(wrapper, name, true).get('input')
    await input.setValue(value)
    await input.trigger('blur')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes).toEqual([])
    wrapper.unmount()
  })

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
    await choose(wrapper, '所属区域', '西区', true)
    await choose(wrapper, '道路等级（故障分级关键输入）', '主干道 (MAIN)', true)
    await choose(wrapper, '点位状态', '暂停', true)
    await wrapper.get('input[type="number"][min="1"]').setValue('2')
    await choose(wrapper, '供电方式（纯属性，无控制能力）', '太阳能', true)
    await field(wrapper, '经度', true).get('input').setValue('114.31')
    await field(wrapper, '纬度', true).get('input').setValue('30.51')
    await wrapper.get('.dialog-grid textarea').setValue('重新核验位置')
    const priorQueries = queries.length
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'patch', url: '/lighting-points/2', body: { region_id: 2, road_level: 'MAIN', status: 'SUSPENDED', lamp_count: 2, power_supply_type: 'SOLAR', longitude: 114.31, latitude: 30.51, description: '重新核验位置' } })
    expect(queries).toHaveLength(priorQueries + 1)
    expect(wrapper.get('[data-testid="point-row-P-2"]').text()).toContain('区域#2')
    expect(wrapper.get('[data-testid="point-row-P-2"]').text()).toContain('主干道')
    expect(wrapper.get('[data-testid="point-row-P-2"]').text()).toContain('暂停')
    expect(wrapper.get('[data-testid="point-row-P-2"]').text()).toContain('太阳能')
    wrapper.unmount()
  })

  it('shows, edits and clears the pole number', async () => {
    const wrapper = await openPoints()
    expect(wrapper.get('[data-testid="point-row-P-2"]').text()).toContain('G-2')
    await wrapper.get('[data-testid="point-row-P-2"] button').trigger('click')
    const input = field(wrapper, '杆号（可选）', true).get('input')
    expect((input.element as HTMLInputElement).value).toBe('G-2')
    await input.setValue('  G-3  ')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes.at(-1)).toMatchObject({ body: { pole_number: 'G-3' } })
    expect(wrapper.get('[data-testid="point-row-P-2"]').text()).toContain('G-3')
    await wrapper.get('[data-testid="point-row-P-2"] button').trigger('click')
    await field(wrapper, '杆号（可选）', true).get('input').setValue('   ')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes.at(-1)).toMatchObject({ body: { pole_number: null } })
    expect(wrapper.get('[data-testid="point-row-P-2"]').text()).toContain('—')
    wrapper.unmount()
  })

  it('rejects a pole number longer than 64 characters', async () => {
    const wrapper = await openPoints()
    await wrapper.get('[data-testid="point-row-P-2"] button').trigger('click')
    await field(wrapper, '杆号（可选）', true).get('input').setValue('杆'.repeat(65))
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    expect(writes).toEqual([])
    wrapper.unmount()
  })

  it('searches by a trimmed keyword and resets the query', async () => {
    const wrapper = await openPoints()
    await wrapper.get('input[placeholder="点位编码 / 杆号 / 名称 / 道路"]').setValue(' G-2 ')
    await choose(wrapper, '区域范围', '东区')
    await choose(wrapper, '点位状态', '暂停')
    await wrapper.findAll('button').find(button => button.text() === '查询')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ keyword: 'G-2', region_id: 1, status: 'SUSPENDED', page: 1 })
    for (const name of ['区域范围', '点位状态']) await field(wrapper, name).get('.arco-select-view-clear-btn').trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '查询')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ region_id: undefined, status: undefined, page: 1 })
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
    expect(wrapper.findComponent(AccessibleModal).props('visible')).toBe(true)
    expect(wrapper.findComponent(AccessibleModal).emitted('update:visible') ?? []).not.toContainEqual([false])
    expect(wrapper.findComponent(AccessibleModal).emitted('close') ?? []).toHaveLength(0)
    expect(wrapper.text()).toContain('安装高度必须大于0且不超过999.99')
    expect((wrapper.get('input[type="number"][step="0.1"]').element as HTMLInputElement).value).toBe(input)
    wrapper.unmount()
  })

  it.each(['点位名称', '道路名称'])('blocks an update with only %s empty', async name => {
    const wrapper = await openPoints()
    await wrapper.get('[data-testid="point-row-P-2"] button').trigger('click')
    await field(wrapper, name, true).get('input').setValue(' ')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes).toEqual([])
    expect(wrapper.findComponent(AccessibleModal).props('visible')).toBe(true)
    wrapper.unmount()
  })

  it('blocks creation with only the point code empty', async () => {
    const wrapper = await openPoints()
    await wrapper.findAll('button').find(button => button.text() === '新增照明点位')!.trigger('click')
    await wrapper.get('input[placeholder="如 雄楚大道 K3+250 左侧第 7 杆"]').setValue('新灯杆')
    await wrapper.get('input[placeholder="如 雄楚大道"]').setValue('东路')
    expect(field(wrapper, '所属区域', true).text()).toContain('东区')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes).toEqual([])
    expect(wrapper.findComponent(AccessibleModal).props('visible')).toBe(true)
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
    await field(wrapper, '杆号（可选）', true).get('input').setValue(' 新杆号 ')
    await wrapper.get('input[type="number"][step="0.1"]').setValue('9.5')
    const priorQueries = queries.length
    await save.trigger('click')
    await flushPromises()
    expect(writes[0]).toMatchObject({ method: 'post', url: '/lighting-points', body: { point_code: 'P-3', pole_number: '新杆号', name: '新灯杆', region_id: 1, install_height_m: 9.5 } })
    expect(queries).toHaveLength(priorQueries + 1)
    expect(wrapper.get('[data-testid="point-row-P-3"]').text()).toContain('新灯杆')
    expect(wrapper.get('[data-testid="point-row-P-2"]').text()).toContain('路口灯')
    wrapper.unmount()
  })

  it('keeps the editor open when active tickets prevent a point update', async () => {
    failUpdate = true
    const wrapper = await openPoints()
    await wrapper.get('[data-testid="point-row-P-2"] button').trigger('click')
    expect(wrapper.get('input[placeholder="如 SL-WH-HGY-00187"]').attributes('disabled')).toBeDefined()
    await wrapper.get('input[placeholder="如 雄楚大道 K3+250 左侧第 7 杆"]').setValue('修改后')
    await choose(wrapper, '所属区域', '西区', true)
    const priorQueries = queries.length
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes).toHaveLength(1)
    expect(writes[0]).toMatchObject({ method: 'patch', url: '/lighting-points/2', body: { region_id: 2, name: '修改后' } })
    expect(queries).toHaveLength(priorQueries)
    expect(wrapper.get('[data-testid="point-row-P-2"]').text()).toContain('路口灯')
    expect(field(wrapper, '所属区域', true).text()).toContain('西区')
    expect(wrapper.findComponent(AccessibleModal).props('visible')).toBe(true)
    expect(wrapper.findComponent(AccessibleModal).emitted('update:visible') ?? []).not.toContainEqual([false])
    expect(wrapper.findComponent(AccessibleModal).emitted('close') ?? []).toHaveLength(0)
    expect(wrapper.text()).toContain('该点位存在活跃故障工单')
    expect((wrapper.get('input[placeholder="如 雄楚大道 K3+250 左侧第 7 杆"]').element as HTMLInputElement).value).toBe('修改后')
    wrapper.unmount()
  })
})
