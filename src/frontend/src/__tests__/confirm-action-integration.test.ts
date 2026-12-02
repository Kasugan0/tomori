import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises } from '@vue/test-utils'
import { createApp } from 'vue'
import ArcoVue from '@arco-design/web-vue'
import { confirmAction, setConfirmContext } from '@/shared/confirm'
import { router } from '@/router'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'

beforeEach(() => {
  const app = createApp({ template: '<div />' })
  app.use(ArcoVue)
  setConfirmContext(app._context)
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
})
afterEach(async () => {
  useAuthStore(pinia).clearSession()
  await router.replace('/login')
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

function dialogButton(dialog: Element, label: string): HTMLButtonElement {
  const button = Array.from(dialog.querySelectorAll('button')).find(item => item.textContent?.trim() === label)
  expect(button).toBeDefined()
  return button!
}

describe('confirmAction with the real modal', () => {
  it('preserves multiline content as plain text with pre-line styling', async () => {
    const content = '派工摘要\n点位：<img src=x>\n处理人：维修员'
    const result = confirmAction({ title: '派工确认', content })
    await flushPromises()
    const dialog = document.querySelector('[role="dialog"][aria-label="派工确认"]')!
    const text = Array.from(dialog.querySelectorAll<HTMLElement>('*')).find(element => element.textContent === content && element.childElementCount === 0)
    expect(text).toBeDefined()
    expect(getComputedStyle(text!).whiteSpace).toBe('pre-line')
    expect(dialog.querySelector('img')).toBeNull()
    dialogButton(dialog, '取消').click()
    await expect(result).resolves.toBe(false)
  })

  it.each([['确定', true], ['取消', false]] as const)('settles %s to %s only after user action', async (label, expected) => {
    let settled = false
    const result = confirmAction({ title: '确认操作', content: '是否继续？' }).then(value => { settled = true; return value })
    await flushPromises()
    expect(settled).toBe(false)
    const dialog = document.querySelector('[role="dialog"][aria-label="确认操作"]')
    expect(dialog).not.toBeNull()
    expect(dialog?.textContent).toContain('是否继续？')
    dialogButton(dialog!, label).click()
    await vi.waitFor(() => expect(settled).toBe(true))
    await expect(result).resolves.toBe(expected)
    expect(document.querySelector('[role="dialog"][aria-label="确认操作"]')).toBeNull()
  })

  it('returns focus to the invoking element after cancellation', async () => {
    const trigger = document.createElement('button')
    document.body.appendChild(trigger)
    try {
      trigger.focus()
      expect(document.activeElement).toBe(trigger)
      const result = confirmAction({ title: '回焦确认', content: '是否继续？' })
      await flushPromises()
      const dialog = document.querySelector('[role="dialog"][aria-label="回焦确认"]')!
      await vi.waitFor(() => expect(dialog.contains(document.activeElement)).toBe(true))
      dialogButton(dialog, '取消').click()
      await expect(result).resolves.toBe(false)
      await vi.waitFor(() => expect(document.activeElement).toBe(trigger))
    } finally {
      trigger.remove()
    }
  })

  it('rejects and removes the host when focus trap activation fails', async () => {
    const getById = document.getElementById.bind(document)
    vi.spyOn(document, 'getElementById').mockImplementation(id => id.startsWith('accessible-modal-') ? null : getById(id))
    const before = document.body.childElementCount
    const result = confirmAction({ title: '激活失败', content: '是否继续？' })
    await expect(result).rejects.toThrow('Modal container not found')
    expect(document.querySelector('[role="dialog"][aria-label="激活失败"]')).toBeNull()
    expect(document.body.childElementCount).toBe(before)
  })

  it('does not accept a late confirmation after cancellation', async () => {
    const result = confirmAction({ title: '迟到操作', content: '是否继续？' })
    await flushPromises()
    const dialog = document.querySelector('[role="dialog"][aria-label="迟到操作"]')!
    const cancel = dialogButton(dialog, '取消')
    const ok = dialogButton(dialog, '确定')
    cancel.click()
    ok.click()
    await expect(result).resolves.toBe(false)
    expect(document.querySelector('[role="dialog"][aria-label="迟到操作"]')).toBeNull()
  })

  it('cancels an outstanding confirmation when the session changes', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    const result = confirmAction({ title: '会话确认', content: '是否继续？' })
    await flushPromises()
    expect(document.querySelector('[role="dialog"][aria-label="会话确认"]')).not.toBeNull()
    auth.clearSession()
    await expect(result).resolves.toBe(false)
    expect(document.querySelector('[role="dialog"][aria-label="会话确认"]')).toBeNull()
  })

  it('cancels an outstanding confirmation after navigation', async () => {
    await router.push('/login')
    const result = confirmAction({ title: '离开确认', content: '是否继续？' })
    await flushPromises()
    expect(document.querySelector('[role="dialog"][aria-label="离开确认"]')).not.toBeNull()
    await router.push('/missing-confirm-test')
    await expect(result).resolves.toBe(false)
    expect(document.querySelector('[role="dialog"][aria-label="离开确认"]')).toBeNull()
  })
})
