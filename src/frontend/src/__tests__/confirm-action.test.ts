import { afterEach, describe, expect, it, vi } from 'vitest'
import { createApp, type App } from 'vue'
import * as Vue from 'vue'
import ArcoVue from '@arco-design/web-vue'
import { confirmAction, setConfirmContext } from '@/shared/confirm'
import { router } from '@/router'
import BlankRoot from './fixtures/blank-root'

vi.mock('vue', async (importOriginal) => {
  const actual = await importOriginal<typeof import('vue')>()
  return { ...actual, watch: vi.fn(actual.watch), render: vi.fn(actual.render) }
})

const apps: Array<{ app: App; host: HTMLElement }> = []

function configuredApp(): App {
  const app = createApp(BlankRoot)
  app.use(ArcoVue)
  const host = document.createElement('div')
  document.body.appendChild(host)
  app.mount(host)
  apps.push({ app, host })
  setConfirmContext(app._context)
  return app
}

afterEach(async () => {
  vi.restoreAllMocks()
  for (const { app, host } of apps.splice(0)) {
    app.unmount()
    host.remove()
  }
  const actual = await vi.importActual<typeof import('vue')>('vue')
  vi.mocked(Vue.watch).mockReset().mockImplementation(actual.watch)
  vi.mocked(Vue.render).mockReset().mockImplementation(actual.render)
})

describe('confirmAction initialization', () => {
  it('rejects without a configured application context', async () => {
    const app = configuredApp()
    app.unmount()
    apps.pop()!.host.remove()
    const originalChildren = document.body.childElementCount
    await expect(confirmAction({ content: '是否继续？' })).rejects.toThrow('Confirm app context is not configured')
    expect(document.body.childElementCount).toBe(originalChildren)
  })

  it('rejects and leaves no host behind when mounting cannot start', async () => {
    configuredApp()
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
    configuredApp()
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
    configuredApp()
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

  it('keeps a newer application context when a previously registered app unmounts', async () => {
    const first = configuredApp()
    configuredApp()
    first.unmount()
    apps.shift()!.host.remove()

    const stopWatch = vi.fn()
    vi.spyOn(router, 'afterEach').mockReturnValue(vi.fn())
    vi.mocked(Vue.watch).mockClear().mockReturnValueOnce(stopWatch as unknown as ReturnType<typeof Vue.watch>)
    vi.mocked(Vue.render).mockClear().mockImplementationOnce(() => { throw new Error('new context reached render') })

    await expect(confirmAction({ content: '是否继续？' })).rejects.toThrow('new context reached render')
    expect(stopWatch).toHaveBeenCalledOnce()
  })

  it('restores the previous live registration after disposing the newest one', async () => {
    const first = configuredApp()
    const second = createApp(BlankRoot)
    const disposeSecond = setConfirmContext(second._context)
    const observed: Array<Vue.AppContext | null> = []
    vi.mocked(Vue.render).mockImplementation(vnode => {
      if (vnode) {
        observed.push(vnode.appContext)
        throw new Error('observed context')
      }
    })
    await expect(confirmAction({ content: 'second' })).rejects.toThrow('observed context')
    disposeSecond()
    await expect(confirmAction({ content: 'first' })).rejects.toThrow('observed context')
    expect(observed).toEqual([second._context, first._context])
  })

  it('does not revive a registration disposed while a newer one is active', async () => {
    const first = configuredApp()
    const second = createApp(BlankRoot)
    const disposeSecond = setConfirmContext(second._context)
    first.unmount()
    apps.pop()!.host.remove()
    vi.mocked(Vue.render).mockImplementationOnce(vnode => {
      expect(vnode!.appContext).toBe(second._context)
      throw new Error('second remains active')
    })
    await expect(confirmAction({ content: 'second' })).rejects.toThrow('second remains active')
    disposeSecond()
    await expect(confirmAction({ content: 'none' })).rejects.toThrow('Confirm app context is not configured')
  })

  it('disposes each registration independently even for the same application', async () => {
    const app = configuredApp()
    const disposeFirst = setConfirmContext(app._context)
    vi.spyOn(router, 'afterEach').mockReturnValue(vi.fn())
    vi.mocked(Vue.render).mockImplementation(() => {})
    const first = confirmAction({ content: 'first' })
    const disposeSecond = setConfirmContext(app._context)
    const second = confirmAction({ content: 'second' })
    let secondSettled = false
    void second.then(() => { secondSettled = true })
    disposeFirst()
    await expect(first).resolves.toBe(false)
    await Promise.resolve()
    expect(secondSettled).toBe(false)
    const third = confirmAction({ content: 'third' })
    disposeSecond()
    await expect(second).resolves.toBe(false)
    await expect(third).resolves.toBe(false)
    app.unmount()
    apps.pop()!.host.remove()
    await expect(confirmAction({ content: 'after dispose' })).rejects.toThrow('Confirm app context is not configured')
  })

  it('unregisters the guard and watch after a normal close', async () => {
    configuredApp()
    const removeGuard = vi.fn()
    const stopWatch = vi.fn()
    vi.spyOn(router, 'afterEach').mockReturnValue(removeGuard)
    vi.mocked(Vue.watch).mockClear().mockReturnValueOnce(stopWatch as unknown as ReturnType<typeof Vue.watch>)
    let close = () => {}
    vi.mocked(Vue.render).mockImplementationOnce(vnode => {
      const component = vnode!.type as unknown as { setup: () => () => Vue.VNode }
      close = component.setup()().props!.onClose as () => void
    })
    const result = confirmAction({ content: 'normal close' })
    close()
    await expect(result).resolves.toBe(false)
    expect(removeGuard).toHaveBeenCalledOnce()
    expect(stopWatch).toHaveBeenCalledOnce()
  })

  it('runs remaining cleanup steps and preserves the first error when earlier cleanups fail', async () => {
    configuredApp()
    const originalChildren = document.body.childElementCount
    const guardError = new Error('guard cleanup denied')
    const removeGuard = vi.fn(() => { throw guardError })
    const stopWatch = vi.fn(() => { throw new Error('watch cleanup denied') })
    vi.spyOn(router, 'afterEach').mockReturnValue(removeGuard)
    vi.mocked(Vue.watch).mockClear().mockReturnValueOnce(stopWatch as unknown as ReturnType<typeof Vue.watch>)
    const partialNode = document.createElement('span')
    const render = vi.mocked(Vue.render).mockClear()
      .mockImplementationOnce((_vnode, host) => {
        host.appendChild(partialNode)
        throw new Error('render denied')
      })
      .mockImplementationOnce(() => { throw new Error('render cleanup denied') })

    await expect(confirmAction({ content: '是否继续？' })).rejects.toThrow('render denied')
    expect(removeGuard).toHaveBeenCalledOnce()
    expect(stopWatch).toHaveBeenCalledOnce()
    expect(render).toHaveBeenCalledTimes(2)
    expect(render.mock.calls[1][0]).toBeNull()
    expect(partialNode.isConnected).toBe(false)
    expect(document.body.childElementCount).toBe(originalChildren)
  })

  it('rejects with the earliest cleanup error when closing fails only during cleanup', async () => {
    configuredApp()
    const originalChildren = document.body.childElementCount
    const guardError = new Error('guard cleanup denied')
    const removeGuard = vi.fn(() => { throw guardError })
    const stopWatch = vi.fn(() => { throw new Error('watch cleanup denied') })
    vi.spyOn(router, 'afterEach').mockReturnValue(removeGuard)
    vi.mocked(Vue.watch).mockClear().mockReturnValueOnce(stopWatch as unknown as ReturnType<typeof Vue.watch>)
    const render = vi.mocked(Vue.render).mockClear()
      .mockImplementationOnce((_vnode, host) => {
        expect(host.isConnected).toBe(true)
      })
      .mockImplementationOnce(() => { throw new Error('render cleanup denied') })

    const pending = confirmAction({ content: '是否继续？' })
    const [afterNavigation] = vi.mocked(router.afterEach).mock.calls[0]
    afterNavigation(router.currentRoute.value, router.currentRoute.value, undefined)

    await expect(pending).rejects.toBe(guardError)
    expect(removeGuard).toHaveBeenCalledOnce()
    expect(stopWatch).toHaveBeenCalledOnce()
    expect(render).toHaveBeenCalledTimes(2)
    expect(document.body.childElementCount).toBe(originalChildren)
  })

  it.each([null, undefined] as const)('preserves %s as the original thrown value even when cleanup throws', async (thrown) => {
    configuredApp()
    const originalChildren = document.body.childElementCount
    const removeGuard = vi.fn(() => { throw new Error('guard cleanup denied') })
    const stopWatch = vi.fn(() => { throw new Error('watch cleanup denied') })
    vi.spyOn(router, 'afterEach').mockReturnValue(removeGuard)
    vi.mocked(Vue.watch).mockClear().mockReturnValueOnce(stopWatch as unknown as ReturnType<typeof Vue.watch>)
    const render = vi.mocked(Vue.render).mockClear()
      .mockImplementationOnce(() => { throw thrown })
      .mockImplementationOnce(() => { throw new Error('render cleanup denied') })

    await expect(confirmAction({ content: '是否继续？' })).rejects.toBe(thrown)
    expect(removeGuard).toHaveBeenCalledOnce()
    expect(stopWatch).toHaveBeenCalledOnce()
    expect(render).toHaveBeenCalledTimes(2)
    expect(document.body.childElementCount).toBe(originalChildren)
  })
})
