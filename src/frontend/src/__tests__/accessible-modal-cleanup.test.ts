import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, mount } from '@vue/test-utils'
import { defineComponent } from 'vue'
import ArcoVue from '@arco-design/web-vue'
import AccessibleModal from '@/components/AccessibleModal.vue'

const fault = vi.hoisted(() => ({ failNextDeactivate: false }))
vi.mock('focus-trap', async (importOriginal) => {
  const original = await importOriginal<typeof import('focus-trap')>()
  return {
    ...original,
    createFocusTrap: (...args: Parameters<typeof original.createFocusTrap>) => {
      const trap = original.createFocusTrap(...args)
      const deactivate = trap.deactivate.bind(trap)
      trap.deactivate = (...options) => {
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
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
})
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })

describe('modal cleanup after deactivation error', () => {
  it('removes the failed top owner so the previously open modal remains usable', async () => {
    const errors: unknown[] = []
    const host = defineComponent({ components: { AccessibleModal }, data: () => ({ child: true }), template: `<div><AccessibleModal :visible="true" title="父窗口"><button id="parent-action">父操作</button></AccessibleModal><AccessibleModal v-if="child" :visible="true" title="子窗口"><button>子操作</button></AccessibleModal></div>` })
    const wrapper = mount(host, { attachTo: document.body, global: { plugins: [ArcoVue], stubs: { transition: false }, config: { errorHandler: error => { errors.push(error) } } } })
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="子窗口"]')?.contains(document.activeElement)).toBe(true))
    fault.failNextDeactivate = true
    await wrapper.setData({ child: false })
    expect(errors.some(error => error instanceof Error && error.message === 'deactivate failed')).toBe(true)
    const parent = document.querySelector('[role="dialog"][aria-label="父窗口"]')!
    await vi.waitFor(() => expect(parent.contains(document.activeElement)).toBe(true))
    const outside = document.createElement('button')
    document.body.appendChild(outside)
    outside.focus()
    expect(parent.contains(document.activeElement)).toBe(true)
    outside.remove()
    wrapper.unmount()
  })
})
