import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import AuthImage from '@/components/AuthImage.vue'
import { validateStaticImageFiles } from '@/shared/upload'
import { useAuthStore } from '@/stores/auth'
import { pinia } from '@/stores/pinia'

const media = vi.hoisted(() => ({ fetch: vi.fn(), fetchUrl: vi.fn() }))
vi.mock('@/shared/api', () => ({
  fetchAuthenticatedMediaBlobUrl: media.fetch,
  fetchAuthenticatedUrlBlobUrl: media.fetchUrl,
}))

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (reason: Error) => void
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no })
  return { promise, resolve, reject }
}

function u32(value: number, little = false): number[] {
  const bytes = new Uint8Array(4)
  new DataView(bytes.buffer).setUint32(0, value, little)
  return Array.from(bytes)
}

const ascii = (text: string) => Array.from(text, char => char.charCodeAt(0))
const pngChunk = (type: string, data: number[]) => [...u32(data.length), ...ascii(type), ...data, 0, 0, 0, 0]
const webpChunk = (type: string, data: number[]) => [...ascii(type), ...u32(data.length, true), ...data, ...(data.length % 2 ? [0] : [])]
const png = (...chunks: number[][]) => [137, 80, 78, 71, 13, 10, 26, 10, ...chunks.flat()]
const webp = (...chunks: number[][]) => {
  const body = [...ascii('WEBP'), ...chunks.flat()]
  return [...ascii('RIFF'), ...u32(body.length, true), ...body]
}
const image = (bytes: number[], format: 'png' | 'webp') => new File([new Uint8Array(bytes)], `image.${format}`, { type: `image/${format}` })

beforeEach(() => {
  media.fetch.mockReset()
  media.fetchUrl.mockReset()
  vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 10, height: 10, close: vi.fn() }))
  vi.stubGlobal('URL', Object.assign(URL, { revokeObjectURL: vi.fn() }))
})
afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks() })

describe('image chunk animation detection', () => {
  it('accepts metadata containing animation labels at non-chunk offsets', async () => {
    const staticPng = png(pngChunk('tEXt', ascii('Comment\0acTL IDAT')), pngChunk('IDAT', []))
    const staticWebp = webp(webpChunk('EXIF', ascii('ANIM!')), webpChunk('VP8 ', [0]))
    expect(await validateStaticImageFiles([image(staticPng, 'png')])).toEqual({ valid: true })
    expect(await validateStaticImageFiles([image(staticWebp, 'webp')])).toEqual({ valid: true })
  })

  it('rejects real animation chunks beyond the former header limit and WebP animation flag', async () => {
    const apng = png(pngChunk('tEXt', Array(4100).fill(0)), pngChunk('acTL', Array(8).fill(0)), pngChunk('IDAT', []))
    const animatedWebp = webp(webpChunk('EXIF', [1]), webpChunk('ANIM', Array(6).fill(0)))
    const flaggedWebp = webp(webpChunk('VP8X', [2, ...Array(9).fill(0)]))
    for (const file of [image(apng, 'png'), image(animatedWebp, 'webp'), image(flaggedWebp, 'webp')]) {
      expect(await validateStaticImageFiles([file])).toMatchObject({ valid: false, code: 'UNSUPPORTED_IMAGE_FORMAT', message: expect.stringContaining('多帧动图') })
    }
    expect(createImageBitmap).not.toHaveBeenCalled()
  })
})

describe('authenticated image request ownership', () => {
  it('keeps the latest loading state and releases a late result', async () => {
    const first = deferred<string>()
    const second = deferred<string>()
    media.fetchUrl.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)
    const wrapper = mount(AuthImage, { props: { src: '/first' } })
    await wrapper.setProps({ src: '/second' })
    first.resolve('blob:first')
    await flushPromises()
    expect(wrapper.text()).toContain('加载中')
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:first')
    second.resolve('blob:second')
    await flushPromises()
    expect(wrapper.get('img').attributes('src')).toBe('blob:second')
    wrapper.unmount()
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:second')
  })

  it('preserves the current image when an older response arrives last', async () => {
    const old = deferred<string>()
    const current = deferred<string>()
    media.fetchUrl.mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise)
    const wrapper = mount(AuthImage, { props: { src: '/old' } })
    await wrapper.setProps({ src: '/current' })
    current.resolve('blob:current')
    await flushPromises()
    old.resolve('blob:stale')
    await flushPromises()
    expect(wrapper.get('img').attributes('src')).toBe('blob:current')
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:stale')
    expect(URL.revokeObjectURL).not.toHaveBeenCalledWith('blob:current')
    wrapper.unmount()
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:current')
  })

  it('ignores stale failures and reclaims a result arriving after unmount', async () => {
    const first = deferred<string>()
    const second = deferred<string>()
    media.fetch.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise)
    const wrapper = mount(AuthImage, { props: { evidenceId: 1 } })
    await wrapper.setProps({ evidenceId: 2 })
    first.reject(new Error('old failure'))
    await flushPromises()
    expect(wrapper.text()).toContain('加载中')
    wrapper.unmount()
    second.resolve('blob:late')
    await flushPromises()
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:late')
  })

  it('revokes the previous session image and reloads unchanged props', async () => {
    const next = deferred<string>()
    media.fetch.mockResolvedValueOnce('blob:session-one').mockReturnValueOnce(next.promise)
    const wrapper = mount(AuthImage, { props: { evidenceId: 42 } })
    await flushPromises()
    expect(wrapper.get('img').attributes('src')).toBe('blob:session-one')
    useAuthStore(pinia).sessionGeneration++
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:session-one')
    await wrapper.vm.$nextTick()
    expect(wrapper.text()).toContain('加载中')
    expect(media.fetch).toHaveBeenCalledTimes(2)
    next.resolve('blob:session-two')
    await flushPromises()
    expect(wrapper.get('img').attributes('src')).toBe('blob:session-two')
    wrapper.unmount()
  })

  it('discards a pending response from the previous session', async () => {
    const old = deferred<string>()
    const current = deferred<string>()
    media.fetch.mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise)
    const wrapper = mount(AuthImage, { props: { evidenceId: 42 } })
    useAuthStore(pinia).sessionGeneration++
    old.resolve('blob:old-session')
    await flushPromises()
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:old-session')
    expect(wrapper.text()).toContain('加载中')
    current.resolve('blob:new-session')
    await flushPromises()
    expect(wrapper.get('img').attributes('src')).toBe('blob:new-session')
    wrapper.unmount()
  })

  it('does not revoke an externally owned blob and clears loading for inline sources', async () => {
    const pending = deferred<string>()
    media.fetchUrl.mockReturnValueOnce(pending.promise)
    const wrapper = mount(AuthImage, { props: { src: '/first' } })
    await wrapper.setProps({ src: 'blob:external' })
    expect(wrapper.get('img').attributes('src')).toBe('blob:external')
    pending.resolve('blob:old')
    await flushPromises()
    await wrapper.get('img').trigger('error')
    wrapper.unmount()
    expect(URL.revokeObjectURL).toHaveBeenCalledWith('blob:old')
    expect(URL.revokeObjectURL).not.toHaveBeenCalledWith('blob:external')
  })
})
