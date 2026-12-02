import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosAdapter, type AxiosResponse } from 'axios'
import AuthImage from '@/components/AuthImage.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'

const originalAdapter = apiClient.defaults.adapter
const wrappers: Array<ReturnType<typeof mount>> = []

beforeEach(() => {
  useAuthStore(pinia).clearSession()
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL = vi.fn(() => 'blob:rendered')
    static revokeObjectURL = vi.fn()
  })
})

afterEach(() => {
  for (const wrapper of wrappers.splice(0)) {
    if (!wrapper.vm.$.isUnmounted) wrapper.unmount()
  }
  apiClient.defaults.adapter = originalAdapter
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('authenticated evidence image', () => {
  it('loads a protected URL and revokes its prior blob when the source changes', async () => {
    const requested: string[] = []
    apiClient.defaults.adapter = async config => {
      requested.push(config.url ?? '')
      return { data: new Blob(['image']), status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const wrapper = mount(AuthImage, { props: { src: '/api/v1/media/first' } })
    wrappers.push(wrapper)
    await flushPromises()
    expect(requested).toEqual(['/media/first'])
    expect(wrapper.get('img').attributes('src')).toBe('blob:rendered')
    await wrapper.setProps({ src: '/api/v1/media/second' })
    await flushPromises()
    expect(requested).toEqual(['/media/first', '/media/second'])
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:rendered')
    await wrapper.get('img').trigger('error')
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.text()).toContain('暂无图像或无权访问')
    wrapper.unmount()
  })

  it('loads an evidence blob through the authenticated client and releases the object URL', async () => {
    const requested: string[] = []
    apiClient.defaults.adapter = async config => {
      requested.push(config.url ?? '')
      return { data: new Blob(['image']), status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const wrapper = mount(AuthImage, { props: { evidenceId: 12, variant: 'annotated', alt: '现场图' } })
    wrappers.push(wrapper)
    await flushPromises()
    expect(requested).toEqual(['/evidence/12/annotated'])
    expect(wrapper.get('img').attributes('src')).toBe('blob:rendered')
    expect(wrapper.get('img').attributes('alt')).toBe('现场图')
    wrapper.unmount()
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:rendered')
  })

  it('renders a failure instead of a broken image for forbidden evidence', async () => {
    apiClient.defaults.adapter = (async config => {
      const response: AxiosResponse = { data: {}, status: 403, statusText: 'Forbidden', headers: new AxiosHeaders(), config }
      throw new AxiosError('forbidden', undefined, config, undefined, response)
    }) satisfies AxiosAdapter
    const wrapper = mount(AuthImage, { props: { evidenceId: 9 } })
    wrappers.push(wrapper)
    await flushPromises()
    expect(wrapper.find('img').exists()).toBe(false)
    expect(wrapper.text()).toContain('暂无图像或无权访问')
    wrapper.unmount()
  })

  it('renders an inline data image without a network request', async () => {
    const request = vi.fn()
    apiClient.defaults.adapter = request
    const wrapper = mount(AuthImage, { props: { src: 'data:image/png;base64,AA==' } })
    wrappers.push(wrapper)
    await flushPromises()
    expect(wrapper.get('img').attributes('src')).toBe('data:image/png;base64,AA==')
    expect(request).not.toHaveBeenCalled()
    wrapper.unmount()
  })
})
