import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ArcoVue from '@arco-design/web-vue'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { createMemoryHistory, createRouter } from 'vue-router'
import AuditLogView from '@/views/admin/AuditLogView.vue'
import AccessibleModal from '@/components/AccessibleModal.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'

const originalAdapter = apiClient.defaults.adapter
enableAutoUnmount(afterEach)
beforeEach(() => {
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
})
afterEach(() => { apiClient.defaults.adapter = originalAdapter; vi.restoreAllMocks(); vi.unstubAllGlobals() })

describe('audit log', () => {
  it('loads remote page two once and opens the second row snapshot', async () => {
    const pages: number[] = []
    apiClient.defaults.adapter = async config => {
      if (config.url !== '/audit-logs') return { data: { items: [], total: 0 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
      pages.push(Number(config.params.page))
      const rows = [1, 2].map(id => ({ id, actor_username: 'admin', actor_role_code: 'ADMIN', action: 'UPDATE', resource_type: 'ticket', resource_id: id, ticket_id: id, response_status: 200, request_id: `req-${id}`, method: 'POST', path: '/tickets', request_payload: { selected: id }, business_snapshot_json: { row: id }, created_at: '2026-01-01' }))
      return { data: { items: rows, total: 61, page: Number(config.params.page), page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/audit', component: AuditLogView }, { path: '/tickets/:ticketId', component: { template: '<div />' } }] })
    await router.push('/audit')
    await router.isReady()
    const wrapper = mount(AuditLogView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    const count = pages.length
    await wrapper.findAll('li.arco-pagination-item').find(item => item.text() === '2')!.trigger('click')
    await flushPromises()
    expect(pages).toHaveLength(count + 1)
    expect(pages.at(-1)).toBe(2)
    const beforeEnter = pages.length
    await wrapper.get('#audit-action').setValue('UPDATE')
    await wrapper.get('#audit-action').trigger('keydown', { key: 'Enter', code: 'Enter', keyCode: 13 })
    await flushPromises()
    expect(pages).toHaveLength(beforeEnter + 1)
    expect(pages.at(-1)).toBe(1)
    const row = wrapper.get('[data-testid="audit-log-row-1"]')
    expect(row.text()).toContain('req-2')
    await row.get('button').trigger('click')
    expect(wrapper.get('[aria-label="请求载荷 JSON，可滚动查看"]').text()).toContain('"selected": 2')
    expect(wrapper.get('[aria-label="业务快照 JSON，可滚动查看"]').text()).toContain('"row": 2')
    wrapper.unmount()
  })

  it('shows a loading failure and allows retry', async () => {
    let requests = 0
    apiClient.defaults.adapter = async config => {
      if (config.url === '/audit-logs') {
        requests += 1
        if (requests === 1) {
          const response: AxiosResponse = { data: { error: { code: 'INTERNAL_ERROR', message: '审计加载失败' } }, status: 500, statusText: 'Error', headers: new AxiosHeaders(), config }
          throw new AxiosError('failed', undefined, config, undefined, response)
        }
        return { data: { items: [], total: 0, page: 1, page_size: 30 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
      }
      return { data: { items: [], total: 0, page: 1, page_size: 100 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/audit', component: AuditLogView }] })
    await router.push('/audit')
    await router.isReady()
    const wrapper = mount(AuditLogView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    expect(requests).toBe(1)
    expect(useErrorBannerStore(pinia).banner).toMatchObject({ httpStatus: 500, message: '审计加载失败（请求编号：-）' })
    expect(wrapper.get('[aria-labelledby="audit-results-title"]').attributes('aria-busy')).toBe('false')
    await wrapper.findAll('button').find(button => button.text() === '刷新')!.trigger('click')
    await flushPromises()
    expect(requests).toBe(2)
    wrapper.unmount()
    useErrorBannerStore(pinia).clear()
  })

  it('shows an anonymous failed request and its error code in the audit trail', async () => {
    apiClient.defaults.adapter = async config => ({
      data: config.url === '/audit-logs'
        ? { items: [{ id: 1, actor_username: null, actor_role_code: null, action: 'LOGIN_FAILED', resource_type: 'session', resource_id: null, response_status: 401, error_code: 'TOKEN_INVALID', request_id: 'req-failed', method: 'POST', path: '/auth/login', request_payload: null, business_snapshot_json: null, created_at: '2026-01-01' }], total: 1, page: 1, page_size: 30 }
        : { items: [], total: 0, page: 1, page_size: 100 },
      status: 200, statusText: 'OK', headers: new AxiosHeaders(), config,
    })
    const router = createRouter({ history: createMemoryHistory(), routes: [{ path: '/audit', component: AuditLogView }] })
    await router.push('/audit')
    await router.isReady()
    const wrapper = mount(AuditLogView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    const row = wrapper.get('[data-testid="audit-log-row-0"]')
    expect(row.text()).toContain('匿名')
    expect(row.text()).toContain('401')
    expect(row.text()).toContain('TOKEN_INVALID')
    expect(row.text()).toContain('req-failed')
    await row.get('button').trigger('click')
    expect(wrapper.get('[aria-label="请求载荷 JSON，可滚动查看"]').text()).toBe('null')
    expect(wrapper.get('[aria-label="业务快照 JSON，可滚动查看"]').text()).toBe('null')
    wrapper.unmount()
  })

  it('filters audit records, exposes read-only snapshots, and resets search', async () => {
    const queries: Array<Record<string, unknown>> = []
    const writes: Array<{ method: string | undefined, url: string | undefined }> = []
    apiClient.defaults.adapter = async config => {
      if (config.method !== 'get') writes.push({ method: config.method, url: config.url })
      let data: unknown = { items: [], total: 0, page: 1, page_size: 100 }
      if (config.url === '/accounts') data = { items: [{ id: 7, username: 'tech', full_name: '维修员' }], total: 1, page: 1, page_size: 100 }
      if (config.url === '/audit-logs') {
        queries.push({ ...config.params })
        data = { items: [{ id: 1, actor_username: 'admin', actor_role_code: 'ADMIN', action: 'TICKET_DISPATCHED', resource_type: 'ticket', resource_id: 5, ticket_id: 5, response_status: 200, request_id: 'req-1', method: 'POST', path: '/tickets/5/dispatch', request_payload: { technician_account_id: 7 }, business_snapshot_json: { status: 'DISPATCHED' }, created_at: '2026-01-01' }], total: 1, page: 1, page_size: 30 }
      }
      return { data, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/audit', component: AuditLogView }, { path: '/tickets/:ticketId', component: { template: '<div />' } },
    ] })
    await router.push('/audit')
    await router.isReady()
    const wrapper = mount(AuditLogView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
    await flushPromises()
    const row = wrapper.get('[data-testid="audit-log-row-0"]')
    expect(row.element.tagName).toBe('TR')
    expect(row.text()).toContain('req-1')
    expect(row.get('a[href="/tickets/5"]').text()).toContain('工单#5')
    const label = wrapper.findAll('label').find(item => item.text().includes('操作人'))!
    expect(label).toBeDefined()
    expect(Array.from((label.get('input').element as HTMLInputElement).labels ?? [])).toContain(label.element)
    await label.get('.arco-select').trigger('click')
    await flushPromises()
    const option = Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option')).find(item => item.textContent?.trim() === '维修员 (tech)' && !item.closest('[style*="display: none"]'))
    expect(option).toBeDefined()
    option!.click()
    await flushPromises()
    await wrapper.get('input[placeholder="资源类型"]').setValue(' ticket ')
    await wrapper.get('input[placeholder="动作 (如 TICKET_DISPATCHED)"]').setValue(' TICKET_DISPATCHED ')
    await wrapper.get('input[placeholder="工单 ID"]').setValue('5')
    await wrapper.get('input[placeholder="HTTP 状态"]').setValue('409')
    await wrapper.findAll('button').find(button => button.text() === '筛选')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ actor_account_id: 7, resource_type: 'ticket', action: 'TICKET_DISPATCHED', ticket_id: 5, response_status: 409, page: 1 })
    const trigger = wrapper.get('[data-testid="audit-log-row-0"] button')
    ;(trigger.element as HTMLButtonElement).focus()
    await trigger.trigger('click')
    const dialog = wrapper.get('[role="dialog"][aria-label="审计记录明细（只读）"]')
    await vi.waitFor(() => expect(dialog.element.contains(document.activeElement)).toBe(true))
    expect(dialog.findAll('input, textarea').length).toBe(0)
    expect(wrapper.text()).toContain('technician_account_id')
    expect(wrapper.text()).toContain('DISPATCHED')
    await wrapper.findAll('button').find(button => button.text() === '关闭')!.trigger('click')
    await vi.waitFor(() => expect(wrapper.findComponent(AccessibleModal).emitted('close')).toHaveLength(1))
    await wrapper.findAll('button').find(button => button.text() === '重置')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ action: undefined, ticket_id: undefined, response_status: undefined, page: 1 })
    expect(writes).toEqual([])
    wrapper.unmount()
  })
})
