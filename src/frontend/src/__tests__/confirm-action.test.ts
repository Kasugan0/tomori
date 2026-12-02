import { afterEach, describe, expect, it, vi } from 'vitest'
import { createApp } from 'vue'
import * as Vue from 'vue'
import ArcoVue from '@arco-design/web-vue'
import { confirmAction, setConfirmContext } from '@/shared/confirm'
import { router } from '@/router'

vi.mock('vue', async (importOriginal) => {
  const actual = await importOriginal<typeof import('vue')>()
  return { ...actual, watch: vi.fn(actual.watch), render: vi.fn(actual.render) }
})

afterEach(async () => {
  vi.restoreAllMocks()
  const actual = await vi.importActual<typeof import('vue')>('vue')
  vi.mocked(Vue.watch).mockReset().mockImplementation(actual.watch)
  vi.mocked(Vue.render).mockReset().mockImplementation(actual.render)
})

describe('confirmAction initialization', () => {
  it('rejects without a configured application context', async () => {
    vi.resetModules()
    const { confirmAction: unconfiguredConfirmAction } = await import('@/shared/confirm')
    const originalChildren = document.body.childElementCount
    await expect(unconfiguredConfirmAction({ content: '是否继续？' })).rejects.toThrow('Confirm app context is not configured')
    expect(document.body.childElementCount).toBe(originalChildren)
  })

  it('rejects and leaves no host behind when mounting cannot start', async () => {
    const app = createApp({ template: '<div />' })
    app.use(ArcoVue)
    setConfirmContext(app._context)
    const originalChildren = document.body.childElementCount
    const removeGuard = vi.fn()
    const stopWatch = vi.fn()
    const guard = vi.spyOn(router, 'afterEach').mockReturnValue(removeGuard)
    const watch = vi.mocked(Vue.watch).mockClear().mockReturnValueOnce(stopWatch as unknown as ReturnType<typeof Vue.watch>)
    vi.spyOn(document.body, 'appendChild').mockImplementation(() => { throw new Error('mount denied') })
    await expect(confirmAction({ content: '是否继续？' })).rejects.toThrow('mount denied')
    expect(document.body.childElementCount).toBe(originalChildren)
    expect(guard).toHaveBeenCalledOnce()
    expect(watch).toHaveBeenCalledOnce()
    expect(removeGuard).toHaveBeenCalledOnce()
    expect(stopWatch).toHaveBeenCalledOnce()
  })

  it('rejects, unregisters both callbacks and removes the host when rendering fails', async () => {
    const app = createApp({ template: '<div />' })
    app.use(ArcoVue)
    setConfirmContext(app._context)
    const originalChildren = document.body.childElementCount
    const removeGuard = vi.fn()
    const stopWatch = vi.fn()
    const guard = vi.spyOn(router, 'afterEach').mockReturnValue(removeGuard)
    const watch = vi.mocked(Vue.watch).mockClear().mockReturnValueOnce(stopWatch as unknown as ReturnType<typeof Vue.watch>)
    const partialNode = document.createElement('span')
    partialNode.textContent = 'partial render'
    let hostWasConnected = false
    const render = vi.mocked(Vue.render).mockClear().mockImplementationOnce((_vnode, host) => {
      hostWasConnected = host.isConnected
      host.appendChild(partialNode)
      throw new Error('render denied')
    })

    await expect(confirmAction({ content: '是否继续？' })).rejects.toThrow('render denied')
    expect(guard).toHaveBeenCalledOnce()
    expect(watch).toHaveBeenCalledOnce()
    expect(removeGuard).toHaveBeenCalledOnce()
    expect(stopWatch).toHaveBeenCalledOnce()
    expect(render).toHaveBeenCalledTimes(2)
    expect(render.mock.calls[0][0]).not.toBeNull()
    expect(render.mock.calls[1][0]).toBeNull()
    expect(render.mock.calls[1][1]).toBe(render.mock.calls[0][1])
    expect(hostWasConnected).toBe(true)
    expect(render.mock.calls[0][1].contains(partialNode)).toBe(true)
    expect(render.mock.calls[0][1].isConnected).toBe(false)
    expect(partialNode.isConnected).toBe(false)
    expect(document.body.childElementCount).toBe(originalChildren)
  })

  it('removes the host even when cleanup rendering throws', async () => {
    const app = createApp({ template: '<div />' })
    app.use(ArcoVue)
    setConfirmContext(app._context)
    const originalChildren = document.body.childElementCount
    const removeGuard = vi.fn()
    const stopWatch = vi.fn()
    vi.spyOn(router, 'afterEach').mockReturnValue(removeGuard)
    vi.mocked(Vue.watch).mockReturnValueOnce(stopWatch as unknown as ReturnType<typeof Vue.watch>)
    const partialNode = document.createElement('span')
    const render = vi.mocked(Vue.render).mockClear()
      .mockImplementationOnce((_vnode, host) => {
        host.appendChild(partialNode)
        throw new Error('render denied')
      })
      .mockImplementationOnce(() => { throw new Error('cleanup denied') })

    await expect(confirmAction({ content: '是否继续？' })).rejects.toThrow('render denied')
    expect(removeGuard).toHaveBeenCalledOnce()
    expect(stopWatch).toHaveBeenCalledOnce()
    expect(render).toHaveBeenCalledTimes(2)
    expect(render.mock.calls[1][0]).toBeNull()
    expect(render.mock.calls[1][1]).toBe(render.mock.calls[0][1])
    expect(render.mock.calls[0][1].contains(partialNode)).toBe(true)
    expect(render.mock.calls[0][1].isConnected).toBe(false)
    expect(partialNode.isConnected).toBe(false)
    expect(document.body.childElementCount).toBe(originalChildren)
  })
})
