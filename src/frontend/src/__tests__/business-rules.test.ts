import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ArcoVue from '@arco-design/web-vue'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { setConfirmContext } from '@/shared/confirm'
import AccessibleModal from '@/components/AccessibleModal.vue'
import BusinessRuleAdminView from '@/views/admin/BusinessRuleAdminView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'

const originalAdapter = apiClient.defaults.adapter
let writes: Array<{ method: string | undefined, url: string | undefined, body: unknown }>
let rejectSave = false
let savedRules: Array<Record<string, unknown>> = []
enableAutoUnmount(afterEach)
beforeEach(() => {
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
  writes = []
  rejectSave = false
  savedRules = []
  apiClient.defaults.adapter = async config => {
    const body = typeof config.data === 'string' ? JSON.parse(config.data) : config.data
    if (config.method !== 'get') writes.push({ method: config.method, url: config.url, body })
    if (config.method === 'post' && rejectSave) {
      const response: AxiosResponse = { data: { error: { code: 'VALIDATION_ERROR', message: '规则无效', details: { errors: [{ loc: ['statutory_deadline_hours'], msg: '不可用' }] } } }, status: 422, statusText: 'Invalid', headers: new AxiosHeaders(), config }
      throw new AxiosError('invalid', undefined, config, undefined, response)
    }
    if (config.method === 'patch') {
      const id = Number(config.url?.split('/').at(-1))
      savedRules = savedRules.map(rule => rule.id === id ? { ...rule, ...body } : rule)
    }
    if (config.method === 'post') {
      savedRules = [...savedRules.map(rule => rule.rule_code === body.rule_code ? { ...rule, is_active: false } : rule), { ...body, id: 9, version: 3, is_active: true, created_at: '2026-01-02T00:00:00Z' }]
    }
    const data = config.method === 'get' ? { items: savedRules, total: savedRules.length, page: 1, page_size: 100 } : { id: 1 }
    return { data, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
})
afterEach(() => { useAuthStore(pinia).clearSession(); apiClient.defaults.adapter = originalAdapter; vi.restoreAllMocks(); vi.unstubAllGlobals() })

async function openRules() {
  const wrapper = mount(BusinessRuleAdminView, { attachTo: document.body, global: { plugins: [pinia, ArcoVue], stubs: { transition: false } } })
  setConfirmContext(wrapper.vm.$.appContext)
  await flushPromises()
  return wrapper
}

async function confirmButton(text: '确认' | '取消') {
  const findDialog = () => Array.from(document.querySelectorAll('[role="dialog"]')).find(element => ['确认发布新版本', '确认更改启用状态', '停用当前版本', '启用历史版本'].includes(element.getAttribute('aria-label') ?? ''))
  await vi.waitFor(() => expect(findDialog()).toBeDefined())
  const dialog = findDialog()!
  expect(dialog).toBeDefined()
  await vi.waitFor(() => expect(dialog.contains(document.activeElement)).toBe(true))
  const button = Array.from(dialog.querySelectorAll('button')).find(item => item.textContent?.trim() === text)
  expect(button).toBeDefined()
  button!.click()
  await vi.waitFor(() => expect(dialog.isConnected).toBe(false))
  await flushPromises()
}

describe('business rule versions', () => {
  it('keeps the parent editor open and prevents duplicate publication while saving', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let rejectPublish!: (error: Error) => void
    apiClient.defaults.adapter = config => {
      if (config.method !== 'post') return next(config)
      writes.push({ method: config.method, url: config.url, body: typeof config.data === 'string' ? JSON.parse(config.data) : config.data })
      return new Promise((_resolve, reject) => { rejectPublish = reject })
    }
    const wrapper = await openRules()
    await wrapper.findAll('.nav-item').find(button => button.text().includes('响应与维修时限'))!.trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '调整并发布新版本')!.trigger('click')
    const modal = wrapper.findComponent(AccessibleModal)
    const dialog = wrapper.get('[role="dialog"][aria-label="调整响应与维修时限"]')
    const publish = dialog.findAll('button').find(button => button.text() === '发布新版本')!
    await publish.trigger('click')
    await confirmButton('确认')
    expect(publish.attributes('disabled')).toBeDefined()
    document.documentElement.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    await flushPromises()
    expect(modal.props('visible')).toBe(true)
    expect(modal.emitted('update:visible') ?? []).not.toContainEqual([false])
    const backdrop = dialog.get('.arco-modal-wrapper')
    await backdrop.trigger('mousedown')
    await backdrop.trigger('click')
    await flushPromises()
    expect(modal.props('visible')).toBe(true)
    expect(modal.emitted('update:visible') ?? []).not.toContainEqual([false])
    expect(modal.emitted('close') ?? []).toHaveLength(0)
    await publish.trigger('click')
    expect(writes).toHaveLength(1)
    rejectPublish(new Error('network error'))
    await flushPromises()
    expect(modal.props('visible')).toBe(true)
    expect(dialog.text()).toContain('network error')
    wrapper.unmount()
  })

  it('preserves rule edits when publication is cancelled and publishes only after confirmation', async () => {
    const wrapper = await openRules()
    await wrapper.findAll('.nav-item').find(button => button.text().includes('响应与维修时限'))!.trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '调整并发布新版本')!.trigger('click')
    const deadline = wrapper.get<HTMLInputElement>('input[placeholder="留空表示不单独设置"]')
    await deadline.setValue('36')
    const publish = wrapper.findAll('button').find(button => button.text() === '发布新版本')!
    ;(publish.element as HTMLButtonElement).focus()
    await publish.trigger('click')
    await confirmButton('取消')
    expect(writes).toEqual([])
    expect((deadline.element as HTMLInputElement).value).toBe('36')
    expect(wrapper.findComponent(AccessibleModal).props('visible')).toBe(true)
    const parentDialog = wrapper.get('[role="dialog"][aria-label="调整响应与维修时限"]')
    expect(parentDialog.element.contains(document.activeElement)).toBe(true)
    await publish.trigger('click')
    await confirmButton('确认')
    expect(writes).toHaveLength(1)
    expect(writes[0]).toMatchObject({ method: 'post', url: '/business-rules', body: { rule_code: 'sla_policy', rule_value: { statutory_deadline_hours: 48, response_minutes: 36 } } })
    wrapper.unmount()
  })

  it('loads an array response and displays its active version', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.url === '/business-rules' && config.method === 'get') response.data = [{ id: 8, rule_code: 'sla_policy', version: 2, rule_value: { statutory_deadline_hours: 36, response_minutes: null }, description: null, is_active: true, created_at: '2026-01-01T00:00:00Z' }]
      return response
    }
    const wrapper = await openRules()
    await wrapper.findAll('.nav-item').find(button => button.text().includes('响应与维修时限'))!.trigger('click')
    expect(wrapper.text()).toContain('当前启用 · 版本 2')
    expect(wrapper.text()).toContain('36 小时')
    expect(wrapper.text()).toContain('不单独设置')
    expect(writes).toHaveLength(0)
    wrapper.unmount()
  })

  it.each([true, false])('saves a legacy version description without resubmitting active=%s', async active => {
    savedRules = [{ id: 8, rule_code: 'sla_policy', version: 2, rule_value: { statutory_deadline_hours: 36, response_minutes: null }, description: null, is_active: active, created_at: '2026-01-01T00:00:00Z' }]
    const wrapper = await openRules()
    await wrapper.findAll('.nav-item').find(button => button.text().includes('响应与维修时限'))!.trigger('click')
    await wrapper.findAll('button').find(button => /查看版本[^0-9]*1/.test(button.text()))!.trigger('click')
    await wrapper.get('[data-testid="rule-version-8"]').findAll('button').find(button => button.text() === '编辑说明')!.trigger('click')
    const input = wrapper.get('input[placeholder="例如：调整维修人员推荐权重"]')
    expect((input.element as HTMLInputElement).value).toBe('')
    await input.setValue('历史说明')
    await wrapper.findAll('button').find(button => button.text() === '保存说明和状态')!.trigger('click')
    await flushPromises()
    expect(writes).toEqual([{ method: 'patch', url: '/business-rules/8', body: { description: '历史说明' } }])
    wrapper.unmount()
  })

  it('keeps metadata edits open if activation confirmation is cancelled', async () => {
    savedRules = [{ id: 8, rule_code: 'sla_policy', version: 2, rule_value: { statutory_deadline_hours: 48, response_minutes: null }, description: null, is_active: false, created_at: '2026-01-01T00:00:00Z' }]
    const wrapper = await openRules()
    await wrapper.findAll('.nav-item').find(button => button.text().includes('响应与维修时限'))!.trigger('click')
    await wrapper.findAll('button').find(button => /查看版本[^0-9]*1/.test(button.text()))!.trigger('click')
    await wrapper.get('[data-testid="rule-version-8"]').findAll('button').find(button => button.text() === '编辑说明')!.trigger('click')
    await wrapper.get('input[placeholder="例如：调整维修人员推荐权重"]').setValue('保留的说明')
    await wrapper.get('input[type="checkbox"]').setValue(true)
    await wrapper.findAll('button').find(button => button.text() === '保存说明和状态')!.trigger('click')
    await confirmButton('取消')
    expect(writes).toHaveLength(0)
    expect((wrapper.get('input[placeholder="例如：调整维修人员推荐权重"]').element as HTMLInputElement).value).toBe('保留的说明')
    wrapper.unmount()
  })

  it('shows the exact nested rule location when publication is rejected', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      if (config.method === 'post') {
        const response: AxiosResponse = { data: { error: { code: 'VALIDATION_ERROR', message: '规则无效', details: { errors: [{ loc: ['rules', 0, 'any', 1, 'fault_type'], msg: '条件不合法' }] } } }, status: 422, statusText: 'Invalid', headers: new AxiosHeaders(), config }
        throw new AxiosError('invalid', undefined, config, undefined, response)
      }
      return next(config)
    }
    const wrapper = await openRules()
    await wrapper.findAll('button').find(button => button.text() === '调整并发布新版本')!.trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '发布新版本')!.trigger('click')
    await confirmButton('确认')
    expect(wrapper.get('[role="alert"]').text()).toContain('分级规则 / 第 1 项 / 匹配情形 / 第 2 项 / fault_type：条件不合法')
    expect(wrapper.findAll('button').some(button => button.text() === '发布新版本')).toBe(true)
    wrapper.unmount()
  })

  it('publishes an SLA version without a separate response deadline', async () => {
    savedRules = [{ id: 8, rule_code: 'sla_policy', version: 2, rule_value: { statutory_deadline_hours: 36, response_minutes: 30, emergency_notice_hours: 24 }, description: '现行规则', is_active: true, created_at: '2026-01-01T00:00:00Z' }]
    const wrapper = await openRules()
    await wrapper.findAll('.nav-item').find(button => button.text().includes('响应与维修时限'))!.trigger('click')
    expect(wrapper.text()).toContain('现行规则')
    await wrapper.findAll('button').find(button => button.text() === '调整并发布新版本')!.trigger('click')
    await wrapper.get('input[placeholder="留空表示不单独设置"]').setValue('')
    await wrapper.findAll('button').find(button => button.text() === '发布新版本')!.trigger('click')
    await confirmButton('确认')
    expect(writes).toEqual([{ method: 'post', url: '/business-rules', body: { rule_code: 'sla_policy', description: '现行规则', rule_value: { statutory_deadline_hours: 48, response_minutes: null, emergency_notice_hours: 24 } } }])
    wrapper.unmount()
  })

  it('copies a disabled historical SLA into a valid replacement while preserving its original values', async () => {
    const original = { statutory_deadline_hours: 36, response_minutes: 75, emergency_notice_hours: 12 }
    savedRules = [{ id: 8, rule_code: 'sla_policy', version: 2, rule_value: original, description: '历史 SLA', is_active: false, created_at: '2026-01-01T00:00:00Z' }]
    const wrapper = await openRules()
    await wrapper.findAll('.nav-item').find(button => button.text().includes('响应与维修时限'))!.trigger('click')
    await wrapper.findAll('button').find(button => /查看版本[^0-9]*1/.test(button.text()))!.trigger('click')
    const row = wrapper.get('[data-testid="rule-version-8"]')
    await row.get('summary').trigger('click')
    expect(row.get('details').element.open).toBe(true)
    expect(JSON.parse(row.get('pre').text())).toEqual(original)
    const activate = row.findAll('button').find(button => button.text() === '启用')!
    expect(activate.attributes('disabled')).toBeDefined()
    await activate.trigger('click')
    expect(writes).toEqual([])
    await row.findAll('button').find(button => button.text() === '编辑说明')!.trigger('click')
    expect(wrapper.get('input[type="checkbox"]').attributes('disabled')).toBeDefined()
    await wrapper.get('[role="dialog"]').findAll('button').find(button => button.text() === '取消')!.trigger('click')
    await row.findAll('button').find(button => button.text() === '基于此版本调整')!.trigger('click')
    const dialog = wrapper.get('[role="dialog"][aria-label="调整响应与维修时限"]')
    expect(dialog.get('[data-testid="sla-repair-hours"]').text()).toBe('48 小时')
    expect(dialog.get<HTMLInputElement>('input[data-testid="sla-response-minutes"]').element.value).toBe('75')
    await dialog.findAll('button').find(button => button.text() === '发布新版本')!.trigger('click')
    await confirmButton('确认')
    expect(writes).toEqual([{ method: 'post', url: '/business-rules', body: { rule_code: 'sla_policy', description: '历史 SLA', rule_value: { ...original, statutory_deadline_hours: 48 } } }])
    expect(JSON.parse(wrapper.get('[data-testid="rule-version-8"] pre').text())).toEqual(original)
    wrapper.unmount()
  })

  it.each([
    ['historical number 36', 36],
    ['zero', 0],
    ['string 48', '48'],
    ['null', null],
    ['missing', undefined],
  ])('blocks applying or publishing raw SLA repair hours: %s', async (_label, hours) => {
    const wrapper = await openRules()
    await wrapper.findAll('.nav-item').find(button => button.text().includes('响应与维修时限'))!.trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '调整并发布新版本')!.trigger('click')
    const dialog = wrapper.get('[role="dialog"][aria-label="调整响应与维修时限"]')
    await dialog.findAll('button').find(button => button.text() === '编辑完整数据')!.trigger('click')
    const raw = JSON.stringify({ statutory_deadline_hours: hours, response_minutes: 30 })
    await dialog.get('textarea[aria-label="完整规则数据"]').setValue(raw)
    for (const action of ['应用数据到表单', '发布新版本']) {
      await dialog.findAll('button').find(button => button.text() === action)!.trigger('click')
      await flushPromises()
      expect(dialog.get('[role="alert"]').text()).toContain('维修截止时间固定为 48 小时')
      expect(dialog.get<HTMLTextAreaElement>('textarea[aria-label="完整规则数据"]').element.value).toBe(raw)
      expect(document.querySelector('[role="dialog"][aria-label="确认发布新版本"]')).toBeNull()
      expect(writes).toEqual([])
    }
    wrapper.unmount()
  })

  it('publishes valid raw SLA data after correcting a rejected draft', async () => {
    const wrapper = await openRules()
    await wrapper.findAll('.nav-item').find(button => button.text().includes('响应与维修时限'))!.trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '调整并发布新版本')!.trigger('click')
    const dialog = wrapper.get('[role="dialog"][aria-label="调整响应与维修时限"]')
    const rawSection = dialog.get<HTMLDetailsElement>('details.raw')
    await rawSection.get('summary').trigger('click')
    expect(rawSection.element.open).toBe(true)
    await rawSection.findAll('button').find(button => button.text() === '编辑完整数据')!.trigger('click')
    const raw = rawSection.get('textarea[aria-label="完整规则数据"]')
    const publish = dialog.findAll('button').find(button => button.text() === '发布新版本')!
    const rule = { statutory_deadline_hours: 48, response_minutes: 60, emergency_notice_hours: 18 }
    await raw.setValue(JSON.stringify({ ...rule, statutory_deadline_hours: 36 }))
    await publish.trigger('click')
    expect(dialog.get('[role="alert"]').text()).toContain('维修截止时间固定为 48 小时')
    expect(writes).toEqual([])
    await raw.setValue(JSON.stringify(rule))
    await rawSection.findAll('button').find(button => button.text() === '应用数据到表单')!.trigger('click')
    expect(dialog.find('[role="alert"]').exists()).toBe(false)
    expect(dialog.get<HTMLInputElement>('input[data-testid="sla-response-minutes"]').element.value).toBe('60')
    await publish.trigger('click')
    await confirmButton('确认')
    expect(writes).toEqual([{ method: 'post', url: '/business-rules', body: { rule_code: 'sla_policy', description: null, rule_value: rule } }])
    wrapper.unmount()
  })

  it('blocks editing an incomplete rules list and recovers on reload', async () => {
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    let first = true
    apiClient.defaults.adapter = async config => {
      const response = await next(config)
      if (config.method === 'get' && first) {
        first = false
        response.data = { items: [], total: 1, page: 1, page_size: 100 }
      }
      return response
    }
    const wrapper = await openRules()
    expect(wrapper.get('[role="alert"]').text()).toContain('规则加载不完整')
    expect(wrapper.findAll('button').some(button => button.text() === '调整并发布新版本')).toBe(false)
    await wrapper.findAll('button').find(button => button.text() === '重新加载')!.trigger('click')
    await flushPromises()
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.findAll('button').some(button => button.text() === '调整并发布新版本')).toBe(true)
    expect(writes).toHaveLength(0)
    wrapper.unmount()
  })

  it.each([[true, '停用', false], [false, '启用', true]] as const)('confirms before changing a version with active=%s', async (active, action, expected) => {
    savedRules = [{ id: 8, rule_code: 'sla_policy', version: 2, rule_value: { statutory_deadline_hours: 48, response_minutes: null }, description: null, is_active: active, created_at: '2026-01-01T00:00:00Z' }]
    const wrapper = await openRules()
    await wrapper.findAll('.nav-item').find(button => button.text().includes('响应与维修时限'))!.trigger('click')
    await wrapper.findAll('button').find(button => /查看版本[^0-9]*1/.test(button.text()))!.trigger('click')
    await wrapper.get('[data-testid="rule-version-8"]').findAll('button').find(button => button.text() === action)!.trigger('click')
    await confirmButton('确认')
    expect(writes).toEqual([{ method: 'patch', url: '/business-rules/8', body: { is_active: expected } }])
    expect(wrapper.get('[data-testid="rule-version-8"]').text()).toContain(expected ? '启用中' : '已停用')
    expect(wrapper.get('[data-testid="rule-version-8"]').findAll('button').some(button => button.text() === (expected ? '停用' : '启用'))).toBe(true)
    wrapper.unmount()
  })

  it('publishes recommendation weights as fractions and preserves extra policy fields', async () => {
    const wrapper = await openRules()
    await wrapper.findAll('.nav-item').find(button => button.text().includes('维修人员推荐'))!.trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '调整并发布新版本')!.trigger('click')
    const numbers = wrapper.findAll('input[type="number"]')
    const publish = wrapper.findAll('button').find(button => button.text() === '发布新版本')!
    await numbers[0].setValue('')
    await publish.trigger('click')
    expect(wrapper.text()).toContain('推荐权重须在')
    expect(writes).toHaveLength(0)
    await numbers[0].setValue('50')
    await numbers[1].setValue('30')
    await numbers[2].setValue('20')
    await numbers[3].setValue('')
    await publish.trigger('click')
    expect(wrapper.text()).toContain('最多推荐人数须为')
    expect(writes).toHaveLength(0)
    await numbers[3].setValue('8')
    await wrapper.findAll('button').find(button => button.text() === '发布新版本')!.trigger('click')
    await confirmButton('确认')
    expect(writes[0]).toMatchObject({ method: 'post', body: { rule_code: 'dispatch_scoring_weights', rule_value: { weights: { workload: 0.5, skill: 0.3, on_time_rate: 0.2 }, max_recommendations: 8, overload_penalty_factor: 0 } } })
    wrapper.unmount()
  })

  it('adds and orders a grading branch with an explicit condition', async () => {
    const wrapper = await openRules()
    await wrapper.findAll('button').find(button => button.text() === '调整并发布新版本')!.trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '添加分级规则')!.trigger('click')
    const publish = wrapper.findAll('button').find(button => button.text() === '发布新版本')!
    await publish.trigger('click')
    expect(wrapper.text()).toContain('规则标识须为')
    let branch = wrapper.findAll('.branch').at(-1)!
    await branch.get('input[maxlength="64"]').setValue('R_NEW')
    await publish.trigger('click')
    expect(wrapper.text()).toContain('请至少设置一个条件')
    const importance = branch.findAll('.check-group').at(-1)!.find('input[type="checkbox"]')
    await importance.setValue(true)
    await importance.setValue(false)
    await publish.trigger('click')
    expect(wrapper.text()).toContain('请至少设置一个条件')
    await importance.setValue(true)
    const condition = branch.get('.condition')
    for (const [name, value] of [['故障类型', '灭灯'], ['道路等级', '主干道'], ['安全隐患', '无']] as const) {
      const label = condition.findAll('label').find(item => item.text().startsWith(name))!
      expect(Array.from((label.get('input').element as HTMLInputElement).labels ?? [])).toContain(label.element)
      await label.get('.arco-select').trigger('click')
      await flushPromises()
      const option = Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option')).find(item => item.textContent?.trim() === value && !item.closest('[style*="display: none"]'))
      expect(option).toBeDefined()
      expect(label.element.closest('[role="dialog"]')?.contains(option!)).toBe(true)
      option!.click()
      await flushPromises()
    }
    await branch.findAll('button').find(button => button.text() === '上移')!.trigger('click')
    branch = wrapper.findAll('.branch')[2]
    expect((branch.get('input[maxlength="64"]').element as HTMLInputElement).value).toBe('R_NEW')
    await publish.trigger('click')
    await confirmButton('确认')
    expect(writes[0]).toMatchObject({ method: 'post', body: { rule_code: 'grading_rules', rule_value: { rules: [expect.anything(), expect.anything(), { rule_id: 'R_NEW', priority: 'P3', any: [{ asset_importance_in: ['CRITICAL'], fault_type: 'LAMP_OUT', road_level: 'MAIN', safety_flag: false }] }, expect.anything()] } } })
    wrapper.unmount()
  })

  it('edits a historical version description and confirms activation', async () => {
    savedRules = [{ id: 8, rule_code: 'sla_policy', version: 2, rule_value: { statutory_deadline_hours: 48, response_minutes: null }, description: '旧说明', is_active: false, created_at: '2026-01-01T00:00:00Z' }]
    const wrapper = await openRules()
    await wrapper.findAll('.nav-item').find(button => button.text().includes('响应与维修时限'))!.trigger('click')
    await wrapper.findAll('button').find(button => /查看版本[^0-9]*1/.test(button.text()))!.trigger('click')
    await wrapper.get('[data-testid="rule-version-8"]').findAll('button').find(button => button.text() === '编辑说明')!.trigger('click')
    await wrapper.get('input[placeholder="例如：调整维修人员推荐权重"]').setValue('新说明')
    await wrapper.get('input[type="checkbox"]').setValue(true)
    await wrapper.findAll('button').find(button => button.text() === '保存说明和状态')!.trigger('click')
    await confirmButton('确认')
    expect(writes[0]).toMatchObject({ method: 'patch', url: '/business-rules/8', body: { description: '新说明', is_active: true } })
    expect(wrapper.get('[data-testid="rule-version-8"]').text()).toContain('新说明')
    expect(wrapper.get('[data-testid="rule-version-8"]').text()).toContain('启用中')
    expect(wrapper.text()).not.toContain('旧说明')
    wrapper.unmount()
  })

  it('does not change an enabled version when confirmation is cancelled', async () => {
    savedRules = [{ id: 8, rule_code: 'sla_policy', version: 2, rule_value: { statutory_deadline_hours: 36, response_minutes: null }, description: null, is_active: true, created_at: '2026-01-01T00:00:00Z' }]
    const wrapper = await openRules()
    await wrapper.findAll('.nav-item').find(button => button.text().includes('响应与维修时限'))!.trigger('click')
    await wrapper.findAll('button').find(button => /查看版本[^0-9]*1/.test(button.text()))!.trigger('click')
    await wrapper.get('[data-testid="rule-version-8"]').findAll('button').find(button => button.text() === '停用')!.trigger('click')
    await confirmButton('取消')
    expect(writes).toHaveLength(0)
    expect(wrapper.text()).toContain('当前启用 · 版本 2')
    wrapper.unmount()
  })

  it.each([
    ['故障优先级', { rules: [] }, '请至少保留一条分级规则'],
    ['故障优先级', { rules: [{ rule_id: 'R1', priority: 'P1', any: [{ safety_flag: true }] }, { rule_id: ' R1 ', priority: 'P2', any: [{ safety_flag: false }] }] }, '规则标识重复'],
    ['故障优先级', { rules: [{ rule_id: 'R1', priority: 'P9', any: [{ safety_flag: true }] }] }, '请选择有效优先级'],
    ['故障优先级', { rules: [{ rule_id: 'R1', priority: 'P1', any: [] }] }, '请至少添加一种匹配情形'],
    ['故障优先级', { rules: [{ rule_id: 'R1', priority: 'P1', any: [{}] }] }, '请至少设置一个条件'],
    ['故障优先级', { rules: [{ rule_id: 'R1', priority: 'P1', any: [{ safety_flag: false }] }], default_rule_id: ' ' }, '未命中时的规则标识须为'],
    ['故障优先级', { rules: [{ rule_id: 'R1', priority: 'P1', any: [{ safety_flag: false }] }], default_rule_id: ' R1 ', default_priority: 'P4' }, '未命中时的规则标识不能与分级规则重复'],
    ['故障优先级', { rules: [{ rule_id: 'R1', priority: 'P1', any: [{ safety_flag: false }] }], default_rule_id: 'DEFAULT', default_priority: 'P3' }, '未命中时的优先级必须为 P4'],
    ['响应与维修时限', { statutory_deadline_hours: 48, response_minutes: 0 }, '响应截止时间须为正整数分钟'],
    ['响应与维修时限', { statutory_deadline_hours: 48, response_minutes: 1.5 }, '响应截止时间须为正整数分钟'],
    ['维修人员推荐', { weights: { workload: 0.5, skill: 0.3, on_time_rate: 0.3 } }, '合计为 100%'],
    ['维修人员推荐', { weights: { workload: -0.1, skill: 0.5, on_time_rate: 0.6 } }, '推荐权重须在'],
    ['维修人员推荐', { weights: { workload: 0.5, skill: 0.3, on_time_rate: 0.2 }, max_recommendations: 51 }, '最多推荐人数须为 1 至 50'],
    ['维修人员推荐', { weights: { workload: 0.5, skill: 0.3, on_time_rate: 0.2 }, max_recommendations: 1.5 }, '最多推荐人数须为 1 至 50'],
    ['返修与人工复核', { max_rework_rounds: 0 }, '最多正常返修轮次须为正整数'],
    ['待确认候选单', { ttl_hours: 0 }, '候选单未确认时限须为正整数小时'],
  ] as const)('prevents publication of invalid %s settings', async (title, value, expectedError) => {
    const wrapper = await openRules()
    await wrapper.findAll('.nav-item').find(button => button.text().includes(title))!.trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '调整并发布新版本')!.trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '编辑完整数据')!.trigger('click')
    await wrapper.get('textarea[aria-label="完整规则数据"]').setValue(JSON.stringify(value))
    await wrapper.findAll('button').find(button => button.text() === '发布新版本')!.trigger('click')
    expect(wrapper.text()).toContain(expectedError)
    expect(writes).toHaveLength(0)
    wrapper.unmount()
  })

  it('validates SLA fields and publishes a new version preserving other settings', async () => {
    const wrapper = await openRules()
    await wrapper.findAll('.nav-item').find(button => button.text().includes('响应与维修时限'))!.trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '调整并发布新版本')!.trigger('click')
    const dialog = wrapper.get('[role="dialog"][aria-label="调整响应与维修时限"]')
    expect(dialog.get('[data-testid="sla-repair-hours"]').text()).toBe('48 小时')
    const response = dialog.get('input[data-testid="sla-response-minutes"]')
    await response.setValue('0')
    const publish = dialog.findAll('button').find(button => button.text() === '发布新版本')!
    await publish.trigger('click')
    expect(dialog.get('[role="alert"]').text()).toContain('响应截止时间须为正整数分钟')
    expect(writes).toHaveLength(0)
    await response.setValue('45')
    await publish.trigger('click')
    await confirmButton('确认')
    expect(writes).toEqual([{ method: 'post', url: '/business-rules', body: { rule_code: 'sla_policy', description: null, rule_value: { statutory_deadline_hours: 48, response_minutes: 45, emergency_notice_hours: 24, applies_to_priorities: ['P1', 'P2', 'P3', 'P4'] } } }])
    expect(wrapper.text()).toContain('当前启用 · 版本 3')
    expect(wrapper.text()).toContain('48 小时')
    expect(wrapper.text()).toContain('45 分钟')
    wrapper.unmount()
  })

  it('retains the editor and reports server-side field validation', async () => {
    rejectSave = true
    const wrapper = await openRules()
    await wrapper.findAll('.nav-item').find(button => button.text().includes('响应与维修时限'))!.trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '调整并发布新版本')!.trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '发布新版本')!.trigger('click')
    await confirmButton('确认')
    expect(wrapper.findComponent(AccessibleModal).props('visible')).toBe(true)
    expect(writes).toHaveLength(1)
    expect(writes[0]).toMatchObject({ method: 'post', url: '/business-rules', body: { rule_code: 'sla_policy', rule_value: { statutory_deadline_hours: 48 } } })
    expect(wrapper.get('[role="alert"]').text()).toContain('维修截止时间：不可用')
    expect(wrapper.findAll('button').some(button => button.text() === '发布新版本')).toBe(true)
    wrapper.unmount()
  })

  it.each(['[', '[]', 'null', '1', '"text"'])('rejects invalid raw rule data %s instead of publishing', async raw => {
    const wrapper = await openRules()
    await wrapper.findAll('button').find(button => button.text() === '调整并发布新版本')!.trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '编辑完整数据')!.trigger('click')
    await wrapper.get('textarea[aria-label="完整规则数据"]').setValue(raw)
    await wrapper.findAll('button').find(button => button.text() === '发布新版本')!.trigger('click')
    expect(wrapper.text()).toContain('请输入完整的 JSON 对象')
    expect(writes).toHaveLength(0)
    wrapper.unmount()
  })
})
