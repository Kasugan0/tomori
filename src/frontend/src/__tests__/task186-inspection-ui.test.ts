import { webcrypto } from 'node:crypto'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import ArcoVue from '@arco-design/web-vue'
import { AxiosHeaders, type InternalAxiosRequestConfig } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import InspectionReportView from '@/views/inspection/InspectionReportView.vue'
import { apiClient } from '@/shared/api'
import { setConfirmContext } from '@/shared/confirm'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useInspectionStore } from '@/stores/inspection'
import { useTicketsStore } from '@/stores/tickets'
import type { AuthMeOut, FaultEvidenceOut, FaultTicketOut } from '@/shared/types'
import type { ConfirmTicketPayload } from '@/api/tickets'

const adapter = apiClient.defaults.adapter
const epoch = '3e3520dc-50a8-4736-a6c6-0f987e283865'

function inspectorMe(accountId: number): AuthMeOut {
  const validFrom = '2000-01-01T00:00:00Z'
  return {
    account: {
      id: accountId, username: `inspector-${accountId}`, full_name: '巡查员', employee_no: null, phone: null,
      email: null, status: 'ACTIVE', role_code: 'INSPECTOR', skills: [], max_active_dispatch: 0,
      token_version: 1, manager_account_id: null, last_login_at: null, created_at: validFrom,
    },
    role_code: 'INSPECTOR',
    scope_authorizations: [{
      id: accountId, account_id: accountId, region_id: 1, scope_type: 'INSPECT', is_active: true,
      valid_from: validFrom, valid_to: null, granted_by_account_id: null, remark: null, created_at: validFrom,
    }],
  }
}

const payload: ConfirmTicketPayload = {
  candidate_decisions: [{ evidence_id: 10, candidate_id: 'a', decision: 'confirmed' }],
  fault_type: 'LAMP_OUT', safety_flag: false, title: '原始标题', description: '原始描述',
}
const ticket = (id: number) => ({ id, status: 'AI_CANDIDATE_PENDING', ticket_no: `T-${id}`, title: '草稿', fault_type: 'LAMP_OUT', description: '草稿描述', lighting_point_id: 2, region_id: 1, facility_asset_id: null } as FaultTicketOut)
const evidence = { id: 10, ai_result_json: { candidates: [] } } as unknown as FaultEvidenceOut
type ConfirmRequest = {
  url: string
  body: unknown
  headers: Record<string, unknown>
  sessionGeneration: number | undefined
}
let calls: ConfirmRequest[]
let hold: Promise<void> | null
let release: () => void

function confirmRequest(config: InternalAxiosRequestConfig): ConfirmRequest {
  const headers = ['Idempotency-Key', 'X-Operation-Version', 'X-Operation-Epoch', 'X-Operation-Id', 'X-Operation-Generation']
  return {
    url: config.url ?? '',
    body: JSON.parse(String(config.data)),
    headers: Object.fromEntries(headers.map(name => [name, config.headers.get(name)])),
    sessionGeneration: config.sessionGeneration,
  }
}

enableAutoUnmount(afterEach)
beforeEach(async () => {
  sessionStorage.clear()
  vi.stubGlobal('crypto', webcrypto)
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
  const auth = useAuthStore(pinia)
  auth.clearSession()
  auth.token = 'token'
  calls = []
  hold = null
  release = () => {}
  apiClient.defaults.adapter = async config => {
    const url = config.url ?? ''
    const confirm = config.method === 'post' && /^\/tickets\/\d+\/confirm$/.test(url)
    if (confirm) {
      calls.push(confirmRequest(config))
      if (calls.length === 1) throw new Error('response lost')
      if (hold) await hold
    }
    let data: unknown = ticket(1)
    if (config.method === 'get' && url === '/auth/me') data = inspectorMe(config.headers.get('Authorization') === 'Bearer new-token' ? 82 : 37)
    if (config.method === 'get' && /^\/tickets\/\d+\/operation-fence$/.test(url)) data = { version: 1, epoch, generation: '7' }
    if (confirm) data = { ...ticket(Number(url.split('/')[2])), status: 'PENDING_DISPATCH' }
    if (url === '/health') data = { upload_limits: { max_files: 10, max_file_bytes: 15728640, ai_request_timeout_ms: 30000 } }
    if (url === '/lighting-points' || url === '/facility-assets') data = { items: [], total: 0, page: 1, page_size: 100 }
    if (config.method === 'get' && url === '/tickets/1') data = { ...ticket(1), evidences: [] }
    return { data, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
  await auth.loadMe()
})
afterEach(() => {
  apiClient.defaults.adapter = adapter
  useAuthStore(pinia).clearSession()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  sessionStorage.clear()
})

async function open() {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/inspection/new', component: InspectionReportView },
    { path: '/tickets/:ticketId', component: { template: '<div />' } },
    { path: '/away', component: { template: '<div>其他页面</div>' } },
  ] })
  await router.push('/inspection/new')
  await router.isReady()
  const wrapper = mount({ template: '<router-view />' }, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
  setConfirmContext(wrapper.vm.$.appContext)
  await flushPromises()
  return { wrapper, router }
}

async function unknown(id = 1) {
  const tickets = useTicketsStore(pinia)
  await expect(tickets.confirm(id, payload)).rejects.toMatchObject({ error: { message: 'response lost' } })
  expect(tickets.ticketIntents[id]).toMatchObject({ kind: 'confirm', phase: 'unknown' })
}

async function confirmDialog(title: string, buttonText: string) {
  const findDialog = () => document.querySelector(`[role="dialog"][aria-label="${title}"]`)
  await vi.waitFor(() => expect(findDialog()).not.toBeNull())
  const dialog = findDialog()!
  const button = Array.from(dialog.querySelectorAll('button')).find(item => item.textContent?.trim() === buttonText)
  expect(button).toBeDefined()
  button!.click()
  await vi.waitFor(() => expect(dialog.isConnected).toBe(false))
  await flushPromises()
}

describe('inspection confirmation recovery UI', () => {
  it('replays a committed submission after leaving and returning to the page', async () => {
    const inspection = useInspectionStore(pinia)
    const candidateEvidence = { id: 10, ai_result_json: { image_width: 100, image_height: 100, image_quality: { quality_grade: 'pass', warnings: [] }, candidates: [
      { candidate_id: 'a', is_fault_candidate: true, candidate_fault_type: 'LAMP_OUT', raw_class: 'lamp_out', fused_confidence: 0.9, bbox_norm: [0.1, 0.2, 0.5, 0.8], opencv_roi_metrics: { fusion_status: 'consistent' }, suggested_severity_hint: 'none', diagnostic_summary: '疑似灭灯' },
    ] } } as unknown as FaultEvidenceOut
    inspection.resumeDraft(ticket(1), [candidateEvidence])
    let writes = 0
    let status: 'AI_CANDIDATE_PENDING' | 'PENDING_DISPATCH' = 'AI_CANDIDATE_PENDING'
    const replayLog = vi.spyOn(console, 'info').mockImplementation(() => {})
    let committed: ConfirmRequest | undefined
    const next = apiClient.defaults.adapter
    if (typeof next !== 'function') throw new Error('expected test adapter')
    apiClient.defaults.adapter = async config => {
      if (config.method !== 'post' || config.url !== '/tickets/1/confirm') return next(config)
      const request = confirmRequest(config)
      calls.push(request)
      if (!committed) {
        expect(status).toBe('AI_CANDIDATE_PENDING')
        committed = structuredClone(request)
        status = 'PENDING_DISPATCH'
        writes++
        throw new Error('response lost after commit')
      }
      expect(request).toEqual(committed)
      expect(status).toBe('PENDING_DISPATCH')
      return { data: { ...ticket(1), status }, status: 200, statusText: 'OK', headers: new AxiosHeaders({ 'x-idempotent-replay': 'true' }), config }
    }
    const { wrapper, router } = await open()
    await wrapper.get('[data-testid="inspection-candidate-confirm-0"]').trigger('click')
    await wrapper.get('[data-testid="inspection-fault-type-select"]').trigger('click')
    await flushPromises()
    const option = Array.from(document.querySelectorAll<HTMLElement>('.arco-select-option')).find(item => item.textContent?.trim() === '灭灯' && !item.closest('[style*="display: none"]'))
    expect(option).toBeDefined()
    option!.click()
    await flushPromises()
    expect(wrapper.get('[data-testid="inspection-submit-btn"]').attributes('disabled')).toBeUndefined()
    await wrapper.get('[data-testid="inspection-submit-btn"]').trigger('click')
    await confirmDialog('提交故障工单确认', '确认提交')
    await vi.waitFor(() => expect(calls).toHaveLength(1))
    expect(status).toBe('PENDING_DISPATCH')
    expect(writes).toBe(1)
    expect(calls[0].headers['Idempotency-Key']).toMatch(/^[a-f0-9]{64}$/)
    expect(calls[0].body).toMatchObject({ fault_type: 'LAMP_OUT', candidate_decisions: [{ evidence_id: 10, candidate_id: 'a', decision: 'confirmed' }] })
    expect(wrapper.find('[data-testid="inspection-confirm-unknown"]').exists()).toBe(true)
    const leaving = router.push('/away')
    await confirmDialog('离开确认', '离开')
    await leaving
    expect(router.currentRoute.value.path).toBe('/away')
    await router.push('/inspection/new')
    await flushPromises()
    const confirmPayloadText = wrapper.get('[data-testid="inspection-confirm-payload"]').text()
    expect(confirmPayloadText).toContain('故障类型：灭灯')
    expect(confirmPayloadText).toContain('证据 ID：10')
    expect(confirmPayloadText).toContain('候选 ID：a')
    expect(confirmPayloadText).toContain('处置：确认')
    await wrapper.get('[data-testid="inspection-confirm-retry"]').trigger('click')
    await flushPromises()
    expect(calls).toHaveLength(2)
    expect(calls[1]).toEqual(calls[0])
    expect(status).toBe('PENDING_DISPATCH')
    expect(writes).toBe(1)
    if (import.meta.env.DEV) expect(replayLog).toHaveBeenCalledWith('[tomori] X-Idempotent-Replay: true', '/tickets/1/confirm', 200)
    expect(router.currentRoute.value.path).toBe('/tickets/1')
  })

  it.each(['manual', 'invalid'] as const)('shows and retries the original request when the current form is %s', async state => {
    const inspection = useInspectionStore(pinia)
    inspection.resumeDraft(ticket(1), [evidence])
    await unknown()
    inspection.title = '当前标题'
    inspection.description = '当前描述'
    inspection.manualMode = state === 'manual'
    inspection.lightingPointId = null
    inspection.selectedMainFaultType = null
    const { wrapper, router } = await open()
    expect(wrapper.get('[data-testid="inspection-confirm-unknown"]').text()).toContain('工单 #1')
    const payloadText = wrapper.get('[data-testid="inspection-confirm-payload"]').text()
    expect(payloadText).toContain('故障类型：灭灯')
    expect(payloadText).toContain('标题：原始标题')
    expect(payloadText).toContain('描述：原始描述')
    expect(payloadText).toContain('证据 ID：10')
    expect(payloadText).toContain('候选 ID：a')
    expect(payloadText).toContain('处置：确认')
    expect(wrapper.get('[data-testid="inspection-manual-mode-toggle"]').attributes('disabled')).toBeDefined()
    await wrapper.get('[data-testid="inspection-manual-mode-toggle"]').trigger('click')
    expect(inspection.manualMode).toBe(state === 'manual')
    expect(wrapper.find('[data-testid="inspection-submit-btn"]').exists()).toBe(false)
    await wrapper.get('[data-testid="inspection-confirm-retry"]').trigger('click')
    await flushPromises()
    expect(calls).toHaveLength(2)
    expect(calls[1]).toEqual(calls[0])
    expect(calls[1]).toEqual({
      url: '/tickets/1/confirm', body: payload, sessionGeneration: useAuthStore(pinia).sessionGeneration,
      headers: {
        'Idempotency-Key': expect.stringMatching(/^[a-f0-9]{64}$/),
        'X-Operation-Version': '1', 'X-Operation-Epoch': epoch,
        'X-Operation-Id': expect.stringMatching(/^[a-f0-9-]{36}$/), 'X-Operation-Generation': '7',
      },
    })
    expect(router.currentRoute.value.path).toBe('/tickets/1')
  })

  it('disables retry while the original request is in flight', async () => {
    useInspectionStore(pinia).resumeDraft(ticket(1), [evidence])
    await unknown()
    hold = new Promise<void>(resolve => { release = resolve })
    const { wrapper, router } = await open()
    await wrapper.get('[data-testid="inspection-confirm-retry"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="inspection-confirm-retry"]').attributes('disabled')).toBeDefined()
    await wrapper.get('[data-testid="inspection-confirm-retry"]').trigger('click')
    expect(calls).toHaveLength(2)
    release()
    await flushPromises()
    expect(router.currentRoute.value.path).toBe('/tickets/1')
  })

  it('lists the account’s pending confirmation and locks only its matching draft', async () => {
    const inspection = useInspectionStore(pinia)
    await unknown()
    inspection.resumeDraft(ticket(2), [evidence])
    const { wrapper } = await open()
    expect(wrapper.find('[data-testid="inspection-confirm-unknown"]').exists()).toBe(false)
    const pending = (id: number) => wrapper.find(`[data-ticket-id="${id}"] [data-testid="ticket-operation-pending"]`)
    const originalRequest = (id: number) => wrapper.findAll('[data-testid="inspection-confirm-unknown"]')
      .find(panel => panel.text().includes(`工单 #${id} 的原请求内容`))
    const manualToggle = () => wrapper.get('[data-testid="inspection-manual-mode-toggle"]')

    expect(pending(1).text()).toContain('工单 #1')
    expect(pending(1).find('[data-testid="inspection-confirm-payload"]').exists()).toBe(false)
    expect(pending(1).find('[data-testid="inspection-confirm-retry"]').exists()).toBe(false)
    expect(pending(2).exists()).toBe(false)
    expect(manualToggle().attributes('disabled')).toBeUndefined()
    await manualToggle().trigger('click')
    await wrapper.get('[data-testid="inspection-fault-desc-input"]').setValue('工单 2 现场说明')
    expect(inspection.description).toBe('工单 2 现场说明')
    expect(wrapper.get('[data-testid="inspection-submit-btn"]').attributes('disabled')).toBeUndefined()

    inspection.resumeDraft(ticket(1), [evidence])
    await flushPromises()
    const panel = originalRequest(1)
    expect(panel).toBeDefined()
    const panelPayloadText = panel!.get('[data-testid="inspection-confirm-payload"]').text()
    expect(panelPayloadText).toContain('故障类型：灭灯')
    expect(panelPayloadText).toContain('标题：原始标题')
    expect(panelPayloadText).toContain('证据 ID：10')
    expect(panelPayloadText).toContain('候选 ID：a')
    expect(panelPayloadText).toContain('处置：确认')
    expect(panel!.get('[data-testid="inspection-confirm-retry"]').attributes('disabled')).toBeUndefined()
    expect(manualToggle().attributes('disabled')).toBeDefined()
    expect(wrapper.find('[data-testid="inspection-submit-btn"]').exists()).toBe(false)

    const auth = useAuthStore(pinia)
    auth.clearSession()
    auth.token = 'new-token'
    await auth.loadMe()
    inspection.resumeDraft(ticket(1), [evidence])
    await flushPromises()
    expect(pending(1).exists()).toBe(false)
    expect(originalRequest(1)).toBeUndefined()
    expect(wrapper.find('[data-testid="inspection-confirm-payload"]').exists()).toBe(false)
    expect(wrapper.find('[data-testid="inspection-confirm-retry"]').exists()).toBe(false)
    expect(manualToggle().attributes('disabled')).toBeUndefined()
    expect(calls).toHaveLength(1)
  })
})
