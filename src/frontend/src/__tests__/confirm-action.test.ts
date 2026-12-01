import { afterEach, describe, expect, it, vi } from 'vitest'
import { createApp } from 'vue'
import ArcoVue from '@arco-design/web-vue'
import { confirmAction, setConfirmContext } from '@/shared/confirm'

afterEach(() => vi.restoreAllMocks())

describe('confirmAction initialization', () => {
  it('rejects without a configured application context', async () => {
    const originalChildren = document.body.childElementCount
    await expect(confirmAction({ content: '是否继续？' })).rejects.toThrow('Confirm app context is not configured')
    expect(document.body.childElementCount).toBe(originalChildren)
  })

  it('rejects and leaves no host behind when mounting cannot start', async () => {
    const app = createApp({ template: '<div />' })
    app.use(ArcoVue)
    setConfirmContext(app._context)
    const originalChildren = document.body.childElementCount
    vi.spyOn(document.body, 'appendChild').mockImplementation(() => { throw new Error('mount denied') })
    await expect(confirmAction({ content: '是否继续？' })).rejects.toThrow('mount denied')
    expect(document.body.childElementCount).toBe(originalChildren)
  })
})
