import { afterEach, describe, expect, it } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { AxiosHeaders } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import AuditLogView from '@/views/admin/AuditLogView.vue'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'

const originalAdapter = apiClient.defaults.adapter
afterEach(() => { apiClient.defaults.adapter = originalAdapter })

describe('audit log', () => {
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
    const wrapper = mount(AuditLogView, { global: { plugins: [pinia, router], stubs: {
      ElSelect: true, ElOption: true, ElTag: { template: '<span><slot /></span>' }, ElPagination: true,
      ElDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>' },
    } } })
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
    apiClient.defaults.adapter = async config => {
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
    const wrapper = mount(AuditLogView, { global: { plugins: [pinia, router], stubs: {
      ElSelect: { props: ['modelValue'], emits: ['update:modelValue'], template: '<select :value="modelValue" @change="$emit(\u0027update:modelValue\u0027, Number($event.target.value))"><slot /></select>' }, ElOption: { props: ['value', 'label'], template: '<option :value="value">{{ label }}</option>' }, ElTag: { template: '<span><slot /></span>' }, ElPagination: true,
      ElDialog: { props: ['modelValue'], template: '<div v-if="modelValue"><slot /><slot name="footer" /></div>' },
    } } })
    await flushPromises()
    expect(wrapper.get('[data-testid="audit-log-row-0"]').text()).toContain('req-1')
    await wrapper.get('select[aria-label="操作人"]').setValue('7')
    await wrapper.get('input[placeholder="资源类型"]').setValue(' ticket ')
    await wrapper.get('input[placeholder="动作 (如 TICKET_DISPATCHED)"]').setValue(' TICKET_DISPATCHED ')
    await wrapper.get('input[placeholder="工单 ID"]').setValue('5')
    await wrapper.get('input[placeholder="HTTP 状态"]').setValue('409')
    await wrapper.findAll('button').find(button => button.text() === '筛选')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ actor_account_id: 7, resource_type: 'ticket', action: 'TICKET_DISPATCHED', ticket_id: 5, response_status: 409, page: 1 })
    await wrapper.get('[data-testid="audit-log-row-0"] button').trigger('click')
    expect(wrapper.text()).toContain('technician_account_id')
    expect(wrapper.text()).toContain('DISPATCHED')
    await wrapper.findAll('button').find(button => button.text() === '关闭')!.trigger('click')
    await wrapper.findAll('button').find(button => button.text() === '重置')!.trigger('click')
    await flushPromises()
    expect(queries.at(-1)).toMatchObject({ action: undefined, ticket_id: undefined, response_status: undefined, page: 1 })
    wrapper.unmount()
  })
})
