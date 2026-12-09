import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import ArcoVue, { Modal } from '@arco-design/web-vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import Host from './fixtures/modal-host'
import SelectHost from './fixtures/modal-select-host'
import NestedHost from './fixtures/modal-nested-host'
import { createReverseHost } from './fixtures/modal-reverse-host'
import ReopenHost from './fixtures/modal-reopen-host'
import SiblingHost from './fixtures/modal-sibling-host'

enableAutoUnmount(afterEach)

beforeEach(() => {
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
})
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })

describe('accessible modal with real Arco components', () => {
  it('names the dialog, traps tab focus and returns focus to its trigger', async () => {
    const wrapper = mount(Host, { attachTo: document.body, global: { plugins: [ArcoVue], stubs: { transition: false } } })
    const trigger = wrapper.get('#launch')
    ;(trigger.element as HTMLButtonElement).focus()
    await trigger.trigger('click')
    await nextTick()
    await flushPromises()
    const dialog = document.querySelector<HTMLElement>('[role="dialog"][aria-label="区域设置"]')
    expect(dialog).not.toBeNull()
    expect(dialog?.getAttribute('aria-modal')).toBe('true')
    await vi.waitFor(() => expect(dialog?.contains(document.activeElement)).toBe(true))
    const first = wrapper.get('#first').element as HTMLButtonElement
    const last = wrapper.get('#last').element as HTMLButtonElement
    dialog!.querySelectorAll<HTMLElement>('button, a[href], input, select, textarea, [tabindex]').forEach(element => {
      if (element !== first && element !== last) element.tabIndex = -1
    })
    first.focus()
    expect(document.activeElement).toBe(first)
    const backwards = new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true })
    first.dispatchEvent(backwards)
    expect(backwards.defaultPrevented).toBe(true)
    expect(dialog?.contains(document.activeElement)).toBe(true)
    expect(document.activeElement).toBe(last)
    const forwards = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true })
    last.dispatchEvent(forwards)
    expect(forwards.defaultPrevented).toBe(true)
    expect(document.activeElement).toBe(first)
    expect(document.activeElement).not.toBe(trigger.element)
    await wrapper.setData({ visible: false })
    await flushPromises()
    await vi.waitFor(() => expect(document.activeElement).toBe(trigger.element))
    wrapper.unmount()
  })

  it('keeps select popup inside its dialog and handles selection', async () => {
    const host = SelectHost
    const wrapper = mount(host, { attachTo: document.body, global: { plugins: [ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    const dialog = document.querySelector<HTMLElement>('[role="dialog"][aria-label="选择区域"]')!
    expect(dialog).not.toBeNull()
    const select = dialog.querySelector<HTMLElement>('.arco-select')!
    expect(select).not.toBeNull()
    select.click()
    await flushPromises()
    const option = Array.from(dialog.querySelectorAll<HTMLElement>('.arco-select-option')).find(item => item.textContent?.trim() === '东区')
    expect(option).toBeDefined()
    option!.click()
    await flushPromises()
    expect(select.textContent).toContain('东区')
    wrapper.unmount()
  })

  it('restores focus to the parent when a nested dialog closes', async () => {
    const host = NestedHost
    const wrapper = mount(host, { attachTo: document.body, global: { plugins: [ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    const opener = wrapper.get('#child-open')
    ;(opener.element as HTMLButtonElement).focus()
    await opener.trigger('click')
    await flushPromises()
    const child = document.querySelector('[role="dialog"][aria-label="子窗口"]')!
    await vi.waitFor(() => expect(child.contains(document.activeElement)).toBe(true))
    await wrapper.setData({ child: false })
    await flushPromises()
    await vi.waitFor(() => expect(document.activeElement).toBe(opener.element))
    wrapper.unmount()
  })

  it.each([false, true])('keeps the child on top when parent open arrives late (teleport=%s)', async teleport => {
    const host = createReverseHost(teleport)
    const wrapper = mount(host, { attachTo: document.body, global: { plugins: [ArcoVue], stubs: { transition: false } } })
    await nextTick()
    await nextTick()
    const modals = wrapper.findAllComponents(Modal)
    expect(modals).toHaveLength(2)
    modals[1].vm.$emit('open')
    await nextTick()
    const child = document.querySelector('[role="dialog"][aria-label="逆序子窗口"]')!
    expect(child).not.toBeNull()
    expect(child.contains(document.activeElement)).toBe(true)
    modals[0].vm.$emit('open')
    await nextTick()
    expect(child.contains(document.activeElement)).toBe(true)
    const parent = document.querySelector('[role="dialog"][aria-label="逆序父窗口"]')!
    const parentButton = Array.from(parent.querySelectorAll('button')).find(button => button.textContent?.trim() === '父操作')
    expect(parentButton).toBeDefined()
    parentButton!.focus()
    expect(child.contains(document.activeElement)).toBe(true)
    wrapper.unmount()
  })

  it.each(['disabled', 'hidden'] as const)('does not return focus to a %s trigger', async state => {
    const wrapper = mount(Host, { attachTo: document.body, global: { plugins: [ArcoVue], stubs: { transition: false } } })
    const trigger = wrapper.get('#launch').element as HTMLButtonElement
    trigger.focus()
    trigger.click()
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="区域设置"]')?.contains(document.activeElement)).toBe(true))
    if (state === 'disabled') trigger.disabled = true
    else trigger.hidden = true
    await wrapper.setData({ visible: false })
    await vi.waitFor(() => expect(wrapper.findComponent(AccessibleModal).emitted('close')).toHaveLength(1))
    expect(document.activeElement).not.toBe(trigger)
    wrapper.unmount()
  })

  it('reopens and restores focus to the trigger after each close', async () => {
    const wrapper = mount(Host, { attachTo: document.body, global: { plugins: [ArcoVue], stubs: { transition: false } } })
    const trigger = wrapper.get('#launch')
    for (let count = 1; count <= 2; count++) {
      ;(trigger.element as HTMLButtonElement).focus()
      await trigger.trigger('click')
      const dialog = document.querySelector('[role="dialog"][aria-label="区域设置"]')!
      await vi.waitFor(() => expect(dialog.contains(document.activeElement)).toBe(true))
      await wrapper.setData({ visible: false })
      await vi.waitFor(() => expect(wrapper.findComponent(AccessibleModal).emitted('close')).toHaveLength(count))
      expect(document.activeElement).toBe(trigger.element)
    }
    wrapper.unmount()
  })

  it('returns focus to the new trigger after a complete close and reopen', async () => {
    const host = ReopenHost
    const wrapper = mount(host, { attachTo: document.body, global: { plugins: [ArcoVue], stubs: { transition: false } } })
    for (const [index, selector] of ['#first-trigger', '#second-trigger'].entries()) {
      const trigger = wrapper.get(selector)
      ;(trigger.element as HTMLButtonElement).focus()
      await trigger.trigger('click')
      const dialog = document.querySelector('[role="dialog"][aria-label="重开窗口"]')!
      await vi.waitFor(() => expect(dialog.contains(document.activeElement)).toBe(true))
      await wrapper.setData({ visible: false })
      await vi.waitFor(() => expect(wrapper.findComponent(AccessibleModal).emitted('close')).toHaveLength(index + 1))
      expect(document.activeElement).toBe(trigger.element)
    }
    wrapper.unmount()
  })

  it('does not steal focus when a non-top sibling is unmounted', async () => {
    const host = SiblingHost
    const wrapper = mount(host, { attachTo: document.body, global: { plugins: [ArcoVue], stubs: { transition: false } } })
    await vi.waitFor(() => expect(document.querySelector('[role="dialog"][aria-label="前台窗口"]')?.contains(document.activeElement)).toBe(true))
    await wrapper.setData({ parent: false })
    const top = document.querySelector('[role="dialog"][aria-label="前台窗口"]')!
    expect(top.contains(document.activeElement)).toBe(true)
    wrapper.unmount()
  })

  it('closes the controlled modal and emits an error if activation fails', async () => {
    const getById = document.getElementById.bind(document)
    vi.spyOn(document, 'getElementById').mockImplementation(id => id.startsWith('accessible-modal-') ? null : getById(id))
    const wrapper = mount(Host, { attachTo: document.body, global: { plugins: [ArcoVue], stubs: { transition: false } } })
    await wrapper.get('#launch').trigger('click')
    const modal = wrapper.findComponent(AccessibleModal)
    await vi.waitFor(() => expect(modal.emitted('error')).toHaveLength(1))
    expect(modal.emitted('update:visible')?.at(-1)).toEqual([false])
    expect(wrapper.vm.visible).toBe(false)
    wrapper.unmount()
  })

  it('releases a dialog unmounted immediately after opening', async () => {
    const wrapper = mount(Host, { attachTo: document.body, global: { plugins: [ArcoVue], stubs: { transition: false } } })
    await wrapper.get('#launch').trigger('click')
    wrapper.unmount()
    await flushPromises()
    expect(document.querySelector('[role="dialog"][aria-label="区域设置"]')).toBeNull()
    const outside = document.createElement('button')
    document.body.appendChild(outside)
    try {
      outside.focus()
      expect(document.activeElement).toBe(outside)
    } finally {
      outside.remove()
    }
  })
})
