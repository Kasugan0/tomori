import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ArcoVue from '@arco-design/web-vue'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { useErrorBannerStore } from '@/stores/errorBanner'
import RegionAdminView from '@/views/admin/RegionAdminView.vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'

const originalAdapter = apiClient.defaults.adapter
enableAutoUnmount(afterEach)
beforeEach(() => {
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
})
afterEach(() => { apiClient.defaults.adapter = originalAdapter; vi.restoreAllMocks(); vi.unstubAllGlobals() })

function selectLabel(wrapper: ReturnType<typeof mount>, label: string) {
  const match = wrapper.findAll('label').find(item => item.find('span').exists() && item.get('span').text() === label)
  expect(match).toBeDefined()
  return match!
}

async function chooseOption(wrapper: ReturnType<typeof mount>, label: string, option: string) {
  await selectLabel(wrapper, label).get('.arco-select').trigger('click')
  await flushPromises()
  const item = Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option')).find(element => element.textContent?.trim() === option)
  expect(item).toBeDefined()
  if (label === '上级区域（可选）') {
    const dialog = document.querySelector('[role="dialog"][aria-label="新增运维区域"]')
    expect(dialog).not.toBeNull()
    expect(dialog!.contains(item!)).toBe(true)
  }
  item!.click()
  await flushPromises()
}

describe('region administration', () => {
  it('gives the focusable select inputs accessible names', async () => {
    apiClient.defaults.adapter = async config => ({ data: [], status: 200, statusText: 'OK', headers: new AxiosHeaders(), config })
    const wrapper = mount(RegionAdminView, { attachTo: document.body, global: { plugins: [pinia, ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    const namedInput = (label: string) => {
      const container = selectLabel(wrapper, label)
      const input = container.get('input').element as HTMLInputElement
      expect(Array.from(input.labels ?? [])).toContain(container.element)
      return Array.from(input.labels ?? []).map(item => item.textContent?.trim()).join(' ')
    }
    expect(namedInput('区域状态')).toContain('区域状态')
    await wrapper.findAll('button').find(button => button.text() === '新增区域')!.trigger('click')
    expect(namedInput('上级区域（可选）')).toContain('上级区域（可选）')
    wrapper.unmount()
  })

  it('reports a rejected write while keeping the edit dialog open', async () => {
    const region = { id: 1, region_code: 'A', name: '东区', level: 3, is_active: true, parent_region_id: null, description: null, created_at: '2026-01-01' }
    apiClient.defaults.adapter = async config => {
      if (config.method === 'patch') {
        const response: AxiosResponse = { data: { error: { code: 'REGION_CONFLICT', message: '冲突' } }, status: 409, statusText: 'Conflict', headers: new AxiosHeaders(), config }
        throw new AxiosError('conflict', undefined, config, undefined, response)
      }
      return { data: [region], status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const wrapper = mount(RegionAdminView, { attachTo: document.body, global: { plugins: [pinia, ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    const row = wrapper.get('[data-testid="region-row-1"]')
    expect(row.element.tagName).toBe('TR')
    const cells = row.findAll('td')
    expect(cells).toHaveLength(8)
    expect(cells.slice(0, 6).map(cell => cell.text())).toEqual(['A', '东区', '3', '—', '启用', '—'])
    expect(cells[6].text()).toContain('2026')
    expect(row.findAll('button').map(button => button.text())).toEqual(['编辑', '停用'])
    await row.findAll('button')[0].trigger('click')
    await wrapper.get('.dialog-grid > label:nth-child(2) input').setValue('东新区')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(useErrorBannerStore(pinia).banner?.httpStatus).toBe(409)
    expect((wrapper.get('.dialog-grid > label:nth-child(2) input').element as HTMLInputElement).value).toBe('东新区')
    expect(wrapper.get('[data-testid="region-row-1"]').text()).toContain('东区')
    wrapper.unmount()
  })

  it('edits and deactivates the chosen record while keeping its code immutable', async () => {
    const writes: unknown[] = []
    const region = { id: 1, region_code: 'A', name: '东区', level: 3, is_active: true, parent_region_id: null, description: null, created_at: '2026-01-01' }
    apiClient.defaults.adapter = async config => {
      if (config.method === 'patch') {
        const body = JSON.parse(String(config.data))
        writes.push({ url: config.url, body })
        Object.assign(region, body)
      }
      return { data: config.method === 'get' ? [region] : region, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const wrapper = mount(RegionAdminView, { attachTo: document.body, global: { plugins: [pinia, ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    await wrapper.get('[data-testid="region-row-1"]').findAll('button')[0].trigger('click')
    expect(wrapper.get('input[placeholder="如 WH-HGY-01"]').attributes('disabled')).toBeDefined()
    await wrapper.get('.dialog-grid > label:nth-child(2) input').setValue('东新区')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes[0]).toEqual({ url: '/regions/1', body: { name: '东新区', parent_region_id: null, level: 3, description: null, is_active: true } })
    expect(wrapper.get('[data-testid="region-row-1"]').text()).toContain('东新区')
    await wrapper.get('[data-testid="region-row-1"]').findAll('button')[1].trigger('click')
    await flushPromises()
    expect(writes[1]).toEqual({ url: '/regions/1', body: { is_active: false } })
    expect(wrapper.get('[data-testid="region-row-1"]').text()).toContain('停用')
    wrapper.unmount()
  })

  it('submits a null parent after a selected parent is cleared', async () => {
    const writes: unknown[] = []
    const parent = { id: 1, region_code: 'A', name: '东区', level: 1, is_active: true, parent_region_id: null, description: null, created_at: '2026-01-01' }
    apiClient.defaults.adapter = async config => {
      if (config.method !== 'get') writes.push({ method: config.method, url: config.url, body: JSON.parse(String(config.data)) })
      return { data: config.method === 'get' ? [parent] : { id: 2 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const wrapper = mount(RegionAdminView, { attachTo: document.body, global: { plugins: [pinia, ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '新增区域')!.trigger('click')
    await wrapper.get('input[placeholder="如 WH-HGY-01"]').setValue('X')
    await wrapper.get('.dialog-grid > label:nth-child(2) input').setValue('新区')
    await chooseOption(wrapper, '上级区域（可选）', '东区 (A)')
    await selectLabel(wrapper, '上级区域（可选）').get('.arco-select-view-clear-btn').trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes).toHaveLength(1)
    expect(writes[0]).toMatchObject({ method: 'post', url: '/regions', body: { parent_region_id: null } })
    expect((writes[0] as { body: unknown }).body).toMatchObject({ parent_region_id: null })
    wrapper.unmount()
  })

  it('keeps the region unchanged when the server rejects a cyclic parent chain', async () => {
    const regions = [
      { id: 1, region_code: 'A', name: '东区', level: 1, is_active: true, parent_region_id: null, description: null, created_at: '2026-01-01' },
      { id: 2, region_code: 'B', name: '东路', level: 2, is_active: true, parent_region_id: 1, description: null, created_at: '2026-01-01' },
    ]
    const writes: unknown[] = []
    apiClient.defaults.adapter = async config => {
      if (config.method === 'patch') {
        writes.push({ method: config.method, url: config.url, body: JSON.parse(String(config.data)) })
        const response: AxiosResponse = { data: { error: { code: 'VALIDATION_ERROR', message: '父级区域形成循环', details: { field: 'parent_region_id' } } }, status: 422, statusText: 'Unprocessable Entity', headers: new AxiosHeaders(), config }
        throw new AxiosError('invalid parent', undefined, config, undefined, response)
      }
      return { data: regions, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const wrapper = mount(RegionAdminView, { attachTo: document.body, global: { plugins: [pinia, ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    await wrapper.get('[data-testid="region-row-1"]').findAll('button')[0].trigger('click')
    await selectLabel(wrapper, '上级区域（可选）').get('.arco-select').trigger('click')
    await flushPromises()
    const option = Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option')).find(element => element.textContent?.trim() === '东路 (B)')
    expect(option).toBeDefined()
    option!.click()
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes).toEqual([{ method: 'patch', url: '/regions/1', body: { name: '东区', parent_region_id: 2, level: 1, description: null, is_active: true } }])
    expect(useErrorBannerStore(pinia).banner).toMatchObject({ httpStatus: 422, code: 'VALIDATION_ERROR', message: '父级区域形成循环' })
    expect(wrapper.findComponent(AccessibleModal).props('visible')).toBe(true)
    expect(wrapper.get('[data-testid="region-row-1"]').findAll('td')[3].text()).toBe('—')
    expect(wrapper.get('[data-testid="region-row-2"]').findAll('td')[3].text()).toBe('东区')
    wrapper.unmount()
  })

  it('prevents duplicate submission while a write is pending and keeps input after failure', async () => {
    let rejectWrite!: (error: Error) => void
    let writes = 0
    apiClient.defaults.adapter = async config => {
      if (config.method !== 'get') {
        writes++
        return await new Promise<AxiosResponse>((_resolve, reject) => { rejectWrite = reject })
      }
      return { data: [], status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const wrapper = mount(RegionAdminView, { attachTo: document.body, global: { plugins: [pinia, ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '新增区域')!.trigger('click')
    await wrapper.get('input[placeholder="如 WH-HGY-01"]').setValue('X')
    const name = wrapper.get('.dialog-grid > label:nth-child(2) input')
    await name.setValue('新区')
    const save = wrapper.findAll('button').find(button => button.text() === '保存')!
    await save.trigger('click')
    expect(save.attributes('disabled')).toBeDefined()
    const cancel = wrapper.findAll('button').find(button => button.text() === '取消')!
    expect(cancel.attributes('disabled')).toBeDefined()
    await cancel.trigger('click')
    const dialog = wrapper.get('[role="dialog"][aria-label="新增运维区域"]')
    const modal = wrapper.findComponent(AccessibleModal)
    expect(modal.props('visible')).toBe(true)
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
    expect(wrapper.find('.dialog-grid').exists()).toBe(true)
    expect(dialog.attributes('style') ?? '').not.toContain('display: none')
    await save.trigger('click')
    expect(writes).toBe(1)
    rejectWrite(new Error('network failure'))
    await flushPromises()
    expect((name.element as HTMLInputElement).value).toBe('新区')
    expect(save.attributes('disabled')).toBeUndefined()
    wrapper.unmount()
  })

  it.each(['', '2.4', '4'])('rejects invalid level %s even after blur', async level => {
    const writes: string[] = []
    apiClient.defaults.adapter = async config => {
      if (config.method !== 'get') writes.push(config.url ?? '')
      return { data: config.method === 'get' ? [] : {}, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const wrapper = mount(RegionAdminView, { attachTo: document.body, global: { plugins: [pinia, ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    await wrapper.findAll('button').find(button => button.text() === '新增区域')!.trigger('click')
    await wrapper.get('input[placeholder="如 WH-HGY-01"]').setValue('X')
    await wrapper.get('.dialog-grid > label:nth-child(2) input').setValue('新区')
    const input = wrapper.get('input[type="number"]')
    await input.setValue(level)
    await input.trigger('blur')
    await wrapper.findAll('button').find(button => button.text() === '保存')!.trigger('click')
    await flushPromises()
    expect(writes).toEqual([])
    expect(wrapper.get('.dialog-grid > label:nth-child(2) input').element).toBeDefined()
    wrapper.unmount()
  })

  it('filters loaded records, validates a new record, and persists a new region', async () => {
    const writes: Array<{ method: string | undefined, url: string | undefined, body: unknown }> = []
    const regions = [
      { id: 1, region_code: 'A', name: '东区', level: 3, is_active: true, parent_region_id: null, description: null, created_at: '2026-01-01' },
      { id: 2, region_code: 'B', name: '西区', level: 3, is_active: false, parent_region_id: null, description: null, created_at: '2026-01-01' },
    ]
    const reads: Array<{ method: string | undefined, url: string | undefined }> = []
    apiClient.defaults.adapter = async config => {
      if (config.method === 'get') {
        reads.push({ method: config.method, url: config.url })
        return { data: [...regions], status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
      }
      const body = JSON.parse(String(config.data))
      writes.push({ method: config.method, url: config.url, body })
      if (config.method === 'post' && config.url === '/regions') {
        regions.push({ ...body, id: 3, is_active: true, created_at: '2026-01-02' })
      }
      return { data: { id: 3 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const wrapper = mount(RegionAdminView, { attachTo: document.body, global: { plugins: [pinia, ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    expect(wrapper.findAll('[data-testid^="region-row-"]')).toHaveLength(2)
    await chooseOption(wrapper, '区域状态', '仅停用')
    expect(wrapper.findAll('[data-testid^="region-row-"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="region-row-2"]').text()).toContain('西区')
    await chooseOption(wrapper, '区域状态', '全部状态')
    await wrapper.get('#region-keyword').setValue('西')
    expect(wrapper.findAll('[data-testid^="region-row-"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="region-row-2"]').text()).toContain('西区')
    await wrapper.findAll('button').find(button => button.text() === '新增区域')!.trigger('click')
    const save = wrapper.findAll('button').find(button => button.text() === '保存')!
    await save.trigger('click')
    expect(writes).toHaveLength(0)
    await wrapper.get('.dialog-grid > label:nth-child(2) input').setValue('新区')
    await save.trigger('click')
    expect(writes).toHaveLength(0)
    await wrapper.get('input[placeholder="如 WH-HGY-01"]').setValue('C')
    await wrapper.get('input[type="number"]').setValue('2')
    await chooseOption(wrapper, '上级区域（可选）', '东区 (A)')
    await wrapper.get('.dialog-grid textarea').setValue('新建区域')
    await save.trigger('click')
    await flushPromises()
    expect(writes).toEqual([{ method: 'post', url: '/regions', body: { region_code: 'C', name: '新区', parent_region_id: 1, level: 2, description: '新建区域' } }])
    expect(reads).toEqual([{ method: 'get', url: '/regions' }, { method: 'get', url: '/regions' }])
    await wrapper.get('#region-keyword').setValue('')
    const createdRow = wrapper.get('[data-testid="region-row-3"]')
    expect(createdRow.findAll('td').slice(0, 6).map(cell => cell.text())).toEqual(['C', '新区', '2', '东区', '启用', '新建区域'])
    wrapper.unmount()
  })
})
