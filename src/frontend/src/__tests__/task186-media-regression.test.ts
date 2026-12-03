import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { AxiosHeaders, type AxiosAdapter } from 'axios'
import AuthImage from '@/components/AuthImage.vue'
import { apiClient } from '@/shared/api'
import { validateStaticImageFiles } from '@/shared/upload'
import { useAuthStore } from '@/stores/auth'
import { pinia } from '@/stores/pinia'

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>(done => { resolve = done })
  return { promise, resolve }
}

const originalAdapter = apiClient.defaults.adapter
const wrappers: Array<ReturnType<typeof mount>> = []
let originalToken: string | null
let originalGeneration: number

beforeEach(() => {
  originalToken = useAuthStore(pinia).token
  originalGeneration = useAuthStore(pinia).sessionGeneration
  vi.stubGlobal('URL', class extends URL {
    static createObjectURL = vi.fn()
    static revokeObjectURL = vi.fn()
  })
})

afterEach(() => {
  for (const wrapper of wrappers.splice(0)) {
    if (!wrapper.vm.$.isUnmounted) wrapper.unmount()
  }
  apiClient.defaults.adapter = originalAdapter
  useAuthStore(pinia).token = originalToken
  useAuthStore(pinia).sessionGeneration = originalGeneration
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

const staticPng = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADHRFWHRDb21tZW50AGFjVEzG7PoNAAAADUlEQVR4nGP4z8DwHwAFAAH/iZk9HQAAAABJRU5ErkJggg=='
const animatedPng = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAACGFjVEwAAAACAAAAAPONk3AAAAAaZmNUTAAAAAAAAAABAAAAAQAAAAAAAAAAAAEACgAAWn8w0AAAAA1JREFUeJxj+M/A8B8ABQAB/4mZPR0AAAAaZmNUTAAAAAEAAAABAAAAAQAAAAAAAAAAAAEACgAAwQzaBAAAABFmZEFUAAAAAnicY2Bg+P8fAAMCAf/1e6XXAAAAAElFTkSuQmCC'

function pngFile(encoded: string, truncate = false): File {
  const bytes = Uint8Array.from(atob(encoded), char => char.charCodeAt(0))
  return new File([truncate ? bytes.slice(0, 20) : bytes], 'image.png', { type: 'image/png' })
}

describe('PNG classification', () => {
  it('accepts a static PNG with acTL in text and rejects a two-frame APNG', async () => {
    const close = vi.fn()
    const decode = vi.fn().mockResolvedValue({ width: 1, height: 1, close })
    vi.stubGlobal('createImageBitmap', decode)
    const still = pngFile(staticPng)
    expect(await validateStaticImageFiles([still])).toEqual({ valid: true })
    expect(decode).toHaveBeenCalledExactlyOnceWith(still)
    expect(close).toHaveBeenCalledOnce()
    expect(await validateStaticImageFiles([pngFile(animatedPng)])).toMatchObject({
      valid: false, code: 'UNSUPPORTED_IMAGE_FORMAT', message: expect.stringContaining('多帧动图'),
    })
    expect(decode).toHaveBeenCalledTimes(1)
  })

  it('reports a decode failure for a truncated PNG with a valid signature', async () => {
    const decode = vi.fn().mockRejectedValue(new Error('corrupt image'))
    vi.stubGlobal('createImageBitmap', decode)
    const damaged = pngFile(staticPng, true)
    expect(await validateStaticImageFiles([damaged])).toMatchObject({
      valid: false, code: 'UNSUPPORTED_IMAGE_FORMAT', message: expect.stringContaining('图像无法解码'),
    })
    expect(decode).toHaveBeenCalledExactlyOnceWith(damaged)
  })
})

describe('AuthImage session and object URL ownership', () => {
  it('reauthorizes on token-only changes and discards late results', async () => {
    const auth = useAuthStore(pinia)
    const generation = auth.sessionGeneration
    const first = deferred<Blob>()
    const old = deferred<Blob>()
    const current = deferred<Blob>()
    const pending = [first, old, current]
    const requests: Array<{ url: string | undefined, authorization: unknown }> = []
    apiClient.defaults.adapter = (async config => {
      const request = pending[requests.length]
      requests.push({ url: config.url, authorization: config.headers.get('Authorization') })
      const data = await request.promise
      return { data, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }) satisfies AxiosAdapter
    vi.mocked(URL.createObjectURL)
      .mockReturnValueOnce('blob:first')
      .mockReturnValueOnce('blob:current')
      .mockReturnValueOnce('blob:late')

    auth.token = 'token-a'
    const wrapper = mount(AuthImage, { props: { src: '/api/v1/media/photo' } })
    wrappers.push(wrapper)
    first.resolve(new Blob(['first']))
    await flushPromises()
    expect(wrapper.get('img').attributes('src')).toBe('blob:first')

    await wrapper.setProps({ src: '/api/v1/media/photo' })
    auth.token = 'token-a'
    expect(requests).toHaveLength(1)
    auth.token = 'token-b'
    expect(URL.revokeObjectURL).toHaveBeenCalledExactlyOnceWith('blob:first')
    auth.token = 'token-c'
    expect(auth.sessionGeneration).toBe(generation)
    expect(requests).toEqual([
      { url: '/media/photo', authorization: 'Bearer token-a' },
      { url: '/media/photo', authorization: 'Bearer token-b' },
      { url: '/media/photo', authorization: 'Bearer token-c' },
    ])

    current.resolve(new Blob(['current']))
    await flushPromises()
    expect(wrapper.get('img').attributes('src')).toBe('blob:current')
    old.resolve(new Blob(['late']))
    await flushPromises()
    expect(wrapper.get('img').attributes('src')).toBe('blob:current')
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:late')
    expect(URL.revokeObjectURL).not.toHaveBeenCalledWith('blob:current')
    wrapper.unmount()
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:current')
  })

  it('retains ownership when its rendered blob becomes the inline src', async () => {
    apiClient.defaults.adapter = (async config => ({
      data: new Blob(['image']), status: 200, statusText: 'OK', headers: new AxiosHeaders(), config,
    })) satisfies AxiosAdapter
    vi.mocked(URL.createObjectURL).mockReturnValue('blob:owned')
    const wrapper = mount(AuthImage, { props: { src: '/api/v1/media/photo' } })
    wrappers.push(wrapper)
    await flushPromises()
    await wrapper.setProps({ src: 'blob:owned' })
    expect(wrapper.get('img').attributes('src')).toBe('blob:owned')
    expect(URL.revokeObjectURL).not.toHaveBeenCalled()
    wrapper.unmount()
    expect(URL.revokeObjectURL).toHaveBeenCalledExactlyOnceWith('blob:owned')
  })

  it.each(['token', 'generation'] as const)(
    'invalidates an owned inline URL when the session %s changes', async change => {
      const auth = useAuthStore(pinia)
      auth.token = 'token-a'
      const adapter = vi.fn<AxiosAdapter>(async config => ({
        data: new Blob(['image']), status: 200, statusText: 'OK', headers: new AxiosHeaders(), config,
      }))
      apiClient.defaults.adapter = adapter
      vi.mocked(URL.createObjectURL).mockReturnValue('blob:owned-session')
      const wrapper = mount(AuthImage, { props: { src: '/api/v1/media/photo' } })
      wrappers.push(wrapper)
      await flushPromises()
      await wrapper.setProps({ src: 'blob:owned-session' })
      auth.token = 'token-a'
      expect(wrapper.get('img').attributes('src')).toBe('blob:owned-session')
      expect(URL.revokeObjectURL).not.toHaveBeenCalled()

      if (change === 'token') auth.token = 'token-b'
      else auth.sessionGeneration++
      await wrapper.vm.$nextTick()
      expect(URL.revokeObjectURL).toHaveBeenCalledExactlyOnceWith('blob:owned-session')
      expect(wrapper.find('img').exists()).toBe(false)
      expect(wrapper.text()).toContain('暂无图像或无权访问')
      expect(adapter).toHaveBeenCalledTimes(1)

      auth.token = 'token-a'
      auth.sessionGeneration = originalGeneration
      await wrapper.vm.$nextTick()
      expect(wrapper.find('img').exists()).toBe(false)
      expect(adapter).toHaveBeenCalledTimes(1)
      wrapper.unmount()
      expect(URL.revokeObjectURL).toHaveBeenCalledTimes(1)
    },
  )

  it('prioritizes evidence identity over an inline URL and reloads on variant, ID and token changes', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token-a'
    const calls: Array<{ url: string | undefined, authorization: unknown }> = []
    apiClient.defaults.adapter = (async config => {
      calls.push({ url: config.url, authorization: config.headers.get('Authorization') })
      return { data: new Blob(['image']), status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }) satisfies AxiosAdapter
    vi.mocked(URL.createObjectURL)
      .mockReturnValueOnce('blob:one')
      .mockReturnValueOnce('blob:variant')
      .mockReturnValueOnce('blob:other-id')
      .mockReturnValueOnce('blob:new-token')
    const wrapper = mount(AuthImage, { props: { evidenceId: 1, src: 'blob:external' } })
    wrappers.push(wrapper)
    await flushPromises()
    expect(wrapper.get('img').attributes('src')).toBe('blob:one')
    await wrapper.setProps({ src: 'blob:one' })
    expect(calls).toHaveLength(1)
    expect(URL.revokeObjectURL).not.toHaveBeenCalled()

    await wrapper.setProps({ variant: 'annotated' })
    await flushPromises()
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:one')
    expect(wrapper.get('img').attributes('src')).toBe('blob:variant')
    await wrapper.setProps({ src: 'blob:variant' })
    await wrapper.setProps({ evidenceId: 2 })
    await flushPromises()
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:variant')
    expect(wrapper.get('img').attributes('src')).toBe('blob:other-id')
    await wrapper.setProps({ src: 'blob:other-id' })
    auth.token = 'token-b'
    await flushPromises()
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:other-id')
    expect(wrapper.get('img').attributes('src')).toBe('blob:new-token')
    expect(calls).toEqual([
      { url: '/evidence/1/raw', authorization: 'Bearer token-a' },
      { url: '/evidence/1/annotated', authorization: 'Bearer token-a' },
      { url: '/evidence/2/annotated', authorization: 'Bearer token-a' },
      { url: '/evidence/2/annotated', authorization: 'Bearer token-b' },
    ])
    wrapper.unmount()
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:new-token')
    expect(URL.revokeObjectURL).not.toHaveBeenCalledWith('blob:external')
  })

  it('releases an authenticated result that arrives after unmount', async () => {
    const pending = deferred<Blob>()
    apiClient.defaults.adapter = (async config => ({
      data: await pending.promise, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config,
    })) satisfies AxiosAdapter
    vi.mocked(URL.createObjectURL).mockReturnValue('blob:after-unmount')
    const wrapper = mount(AuthImage, { props: { evidenceId: 17 } })
    wrappers.push(wrapper)
    wrapper.unmount()
    pending.resolve(new Blob(['late']))
    await flushPromises()
    expect(URL.revokeObjectURL).toHaveBeenCalledExactlyOnceWith('blob:after-unmount')
  })
})
