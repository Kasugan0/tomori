import { afterEach, describe, expect, it } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { useErrorBannerStore } from '@/stores/errorBanner'
import RegionAdminView from '@/views/admin/RegionAdminView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'

const originalAdapter = apiClient.defaults.adapter
afterEach(() => { apiClient.defaults.adapter = originalAdapter })

describe('region administration', () => {
  it('reports a rejected write while keeping the edit dialog open', async () => {
    const region = { id: 1, region_code: 'A', name: '东区', level: 3, is_active: true, parent_region_id: null, description: null, created_at: '2026-01-01' }
    apiClient.defaults.adapter = async config => {
      if (config.method === 'patch') {
        const response: AxiosResponse = { data: { error: { code: 'REGION_CONFLICT', message: '冲突' } }, status: 409, statusText: 'Conflict', headers: new AxiosHeaders(), config }
        throw new AxiosError('conflict', undefined, config, undefined, response)
      }
      return { data: [region], status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const wrapper = mount(RegionAdminView, { global: { plugins: [pinia], stubs: {
      ElSelect: { props: ['modelValue'], emits: ['update:modelValue'], template: '<select :value="modelValue" @change="e => { const v = e.target.value; $emit(\u0027update:modelValue\u0027, v !== \u0027\u0027 && !isNaN(Number(v)) ? Number(v) : v) }"><slot /></select>' }, ElOption: { props: ['value', 'label'], template: '<option :value="value">{{ label }}</option>' }, ElTag: { template: '<span><slot /></span>' },
      ElDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>' },
    } } })
    await flushPromises()
    await wrapper.get('[data-testid="region-row-1"]').findAll('button')[0].trigger('click')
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
    const wrapper = mount(RegionAdminView, { global: { plugins: [pinia], stubs: {
      ElSelect: { props: ['modelValue'], emits: ['update:modelValue'], template: '<select :value="modelValue" @change="e => { const v = e.target.value; $emit(\u0027update:modelValue\u0027, v !== \u0027\u0027 && !isNaN(Number(v)) ? Number(v) : v) }"><slot /></select>' }, ElOption: { props: ['value', 'label'], template: '<option :value="value">{{ label }}</option>' }, ElTag: { template: '<span><slot /></span>' },
      ElDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>' },
    } } })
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

  it('filters loaded records, validates a new record, and persists a new region', async () => {
    const writes: Array<{ method: string | undefined, url: string | undefined, body: unknown }> = []
    const regions = [
      { id: 1, region_code: 'A', name: '东区', level: 3, is_active: true, parent_region_id: null, description: null, created_at: '2026-01-01' },
      { id: 2, region_code: 'B', name: '西区', level: 3, is_active: false, parent_region_id: null, description: null, created_at: '2026-01-01' },
    ]
    apiClient.defaults.adapter = async config => {
      if (config.method !== 'get') writes.push({ method: config.method, url: config.url, body: JSON.parse(String(config.data)) })
      return { data: config.method === 'get' ? regions : { id: 3 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const wrapper = mount(RegionAdminView, { global: { plugins: [pinia], stubs: {
      ElSelect: { props: ['modelValue'], emits: ['update:modelValue'], template: '<select :value="modelValue" @change="e => { const v = e.target.value; $emit(\u0027update:modelValue\u0027, v !== \u0027\u0027 && !isNaN(Number(v)) ? Number(v) : v) }"><slot /></select>' }, ElOption: { props: ['value', 'label'], template: '<option :value="value">{{ label }}</option>' }, ElTag: { template: '<span><slot /></span>' },
      ElDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>' },
    } } })
    await flushPromises()
    expect(wrapper.findAll('[data-testid^="region-row-"]')).toHaveLength(2)
    await wrapper.get('select[aria-label="区域状态"]').setValue('inactive')
    expect(wrapper.findAll('[data-testid^="region-row-"]')).toHaveLength(1)
    expect(wrapper.get('[data-testid="region-row-2"]').text()).toContain('西区')
    await wrapper.get('select[aria-label="区域状态"]').setValue('all')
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
    await wrapper.get('select[aria-label="上级区域（可选）"]').setValue('1')
    await wrapper.get('.dialog-grid textarea').setValue('新建区域')
    await save.trigger('click')
    await flushPromises()
    expect(writes).toEqual([{ method: 'post', url: '/regions', body: { region_code: 'C', name: '新区', parent_region_id: 1, level: 2, description: '新建区域' } }])
    wrapper.unmount()
  })
})
