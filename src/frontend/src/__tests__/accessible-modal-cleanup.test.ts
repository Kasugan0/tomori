import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import ArcoVue from '@arco-design/web-vue'
import AccessibleModal from '@/components/AccessibleModal.vue'

const fault = vi.hoisted(() => ({
  failNextDeactivate: false,
  failBeforeDeactivate: false,
  failActivate: false,
  activationError: new Error('activation failed'),
  returnFocus: [] as Array<boolean | undefined>,
  deactivateReal: [] as Array<() => void>,
}))
vi.mock('focus-trap', async (importOriginal) => {
  const original = await importOriginal<typeof import('focus-trap')>()
  return {
    ...original,
    createFocusTrap: (...args: Parameters<typeof original.createFocusTrap>) => {
      const trap = original.createFocusTrap(...args)
      const deactivate = trap.deactivate.bind(trap)
      const activate = trap.activate.bind(trap)
      trap.activate = (...options) => {
        const result = activate(...options)
        if (fault.failActivate) {
          fault.failActivate = false
          throw fault.activationError
        }
        return result
      }
      fault.deactivateReal.push(() => { deactivate({ returnFocus: false }) })
      trap.deactivate = (...options) => {
        fault.returnFocus.push(options[0]?.returnFocus)
        if (fault.failBeforeDeactivate) {
          fault.failBeforeDeactivate = false
          throw new Error('deactivate failed before cleanup')
        }
        const result = deactivate(...options)
        if (fault.failNextDeactivate) {
          fault.failNextDeactivate = false
          throw new Error('deactivate failed')
        }
        return result
      }
      return trap
    },
  }
})

enableAutoUnmount(afterEach)
beforeEach(() => {
  fault.failNextDeactivate = false
  fault.failBeforeDeactivate = false
  fault.failActivate = false
  fault.returnFocus.length = 0
  fault.deactivateReal.length = 0
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
})
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })

describe('modal cleanup after deactivation error', () => {
  it('removes the failed top owner so the previously open modal remains usable', async () => {
    const errors: unknown[] = []
    const host = defineComponent({ components: { AccessibleModal }, data: () => ({ child: false }), template: `<div><AccessibleModal :visible="true" title="父窗口"><button id="parent-action">父操作</button></AccessibleModal><AccessibleModal v-if="child" :visible="true" title="子窗口"><button>子操作</button></AccessibleModal></div>` })
    const wrapper = mount(host, { attachTo: document.body, global: { plugins: [ArcoVue], stubs: { transition: false }, config: { errorHandler: error => { errors.push(error) } } } })
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="父窗口"]')?.contains(document.activeElement)).toBe(true))
    const parentAction = document.querySelector<HTMLButtonElement>('#parent-action')!
    parentAction.focus()
    expect(document.activeElement).toBe(parentAction)
    await wrapper.setData({ child: true })
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="子窗口"]')?.contains(document.activeElement)).toBe(true))
    fault.failNextDeactivate = true
    await wrapper.setData({ child: false })
    expect(errors.some(error => error instanceof Error && error.message === 'deactivate failed')).toBe(true)
    expect(fault.returnFocus).toEqual([true])
    expect(document.activeElement).toBe(parentAction)
    const parent = document.querySelector('[role="dialog"][aria-label="父窗口"]')!
    await vi.waitFor(() => expect(parent.contains(document.activeElement)).toBe(true))
    const outside = document.createElement('button')
    document.body.appendChild(outside)
    try {
      outside.focus()
      expect(parent.contains(document.activeElement)).toBe(true)
    } finally {
      outside.remove()
    }
    parentAction.focus()
    await wrapper.setData({ child: true })
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="子窗口"]')?.contains(document.activeElement)).toBe(true))
    await wrapper.setData({ child: false })
    expect(fault.returnFocus).toEqual([true, true])
    expect(document.activeElement).toBe(parentAction)
    expect(errors).toHaveLength(1)
    wrapper.unmount()
  })

  it('reactivates the previous owner when deactivation throws before cleanup', async () => {
    const errors: unknown[] = []
    const host = defineComponent({ components: { AccessibleModal }, data: () => ({ child: false }), template: `<div><AccessibleModal :visible="true" title="父窗口"><button>父操作</button></AccessibleModal><AccessibleModal v-if="child" :visible="true" title="子窗口"><button>子操作</button></AccessibleModal></div>` })
    const wrapper = mount(host, { attachTo: document.body, global: { plugins: [ArcoVue], stubs: { transition: false }, config: { errorHandler: error => { errors.push(error) } } } })
    try {
      await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="父窗口"]')?.contains(document.activeElement)).toBe(true))
      await wrapper.setData({ child: true })
      await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="子窗口"]')?.contains(document.activeElement)).toBe(true))
      expect(fault.deactivateReal).toHaveLength(2)
      fault.failBeforeDeactivate = true
      await wrapper.setData({ child: false })
      expect(errors.some(error => error instanceof Error && error.message === 'deactivate failed before cleanup')).toBe(true)
      expect(fault.returnFocus).toEqual([true, false])
      const parent = document.querySelector('[role="dialog"][aria-label="父窗口"]')!
      const outside = document.createElement('button')
      document.body.appendChild(outside)
      try {
        outside.focus()
        expect(parent.contains(document.activeElement)).toBe(true)
      } finally {
        outside.remove()
      }
    } finally {
      fault.failBeforeDeactivate = false
      wrapper.unmount()
      fault.deactivateReal.forEach(deactivate => deactivate())
    }
  })

  it('emits error without close on handleClose deactivation failure and preserves original activation error', async () => {
    const host = defineComponent({ components: { AccessibleModal }, data: () => ({ parent: true, child: false }), template: `<div><AccessibleModal v-model:visible="parent" title="父窗口" :render-to-body="false"><button id="parent-btn">父操作</button></AccessibleModal><AccessibleModal v-model:visible="child" title="子窗口" :render-to-body="false"><button>子操作</button></AccessibleModal></div>` })
    const wrapper = mount(host, { attachTo: document.body, global: { plugins: [ArcoVue], stubs: { transition: false } } })
    const [parentModal, childModal] = wrapper.findAllComponents(AccessibleModal)
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="父窗口"]')?.contains(document.activeElement)).toBe(true))
    await wrapper.setData({ child: true })
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="子窗口"]')?.contains(document.activeElement)).toBe(true))
    fault.failBeforeDeactivate = true
    await wrapper.setData({ child: false })
    await vi.waitFor(() => expect(childModal!.emitted('error')).toHaveLength(1))
    expect((childModal!.emitted('error')![0]![0] as Error).message).toBe('deactivate failed before cleanup')
    expect(childModal!.emitted('close')).toBeUndefined()
    const outside = document.createElement('button')
    document.body.appendChild(outside)
    try {
      outside.focus()
      expect(document.querySelector('[role="dialog"][aria-label="父窗口"]')?.contains(document.activeElement)).toBe(true)
    } finally {
      outside.remove()
    }
    fault.failActivate = true
    fault.failBeforeDeactivate = true
    await wrapper.setData({ child: true })
    await vi.waitFor(() => expect(childModal!.emitted('error')).toHaveLength(3))
    expect(childModal!.emitted('error')![1]![0]).toBe(fault.activationError)
    expect((childModal!.emitted('error')![2]![0] as Error).message).toBe('deactivate failed before cleanup')
    expect(wrapper.vm.child).toBe(false)
    expect(parentModal!.emitted('error')).toBeUndefined()
  })
})
