import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ArcoVue from '@arco-design/web-vue'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { AxiosError, AxiosHeaders } from 'axios'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import { apiClient } from '@/shared/api'
import { setConfirmContext } from '@/shared/confirm'
import { validateStaticImageFiles, type UploadValidationResult } from '@/shared/upload'
import { useAuthStore } from '@/stores/auth'
import { useDispatchesStore } from '@/stores/dispatches'
import { pinia } from '@/stores/pinia'
import RepairDetailView from '@/views/repair/RepairDetailView.vue'
import TicketDetailView from '@/views/tickets/TicketDetailView.vue'

vi.mock('@/shared/upload', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/shared/upload')>(),
  validateStaticImageFiles: vi.fn(),
}))

function pauseValidation() {
  let release!: (result: UploadValidationResult) => void
  const waiting = new Promise<UploadValidationResult>(resolve => { release = resolve })
  vi.mocked(validateStaticImageFiles).mockReturnValueOnce(waiting)
  return () => release({ valid: true })
}

const originalAdapter = apiClient.defaults.adapter
const dispatch = (id: number) => ({ id, ticket_id: id + 2, technician_account_id: 1, status: 'ACCEPTED', region_id: 1, ticket_no: `T-${id + 2}`, dispatched_at: '2026-01-01T00:00:00Z' })
const calls: Array<{ method?: string; url?: string; data: unknown }> = []
const uploads = () => calls.filter(({ method, url }) => method === 'post' && url?.endsWith('/evidences'))
const completions = () => calls.filter(({ method, url }) => method === 'post' && url?.endsWith('/complete'))

function installAdapter(): void {
  let completed = false
  apiClient.defaults.adapter = async config => {
    const url = config.url ?? ''
    const data: unknown = typeof config.data === 'string' ? JSON.parse(config.data) : config.data
    calls.push({ method: config.method, url, data })
    const match = /^\/tickets\/(\d+)$/.exec(url)
    let response: unknown
    if (match) {
      const id = Number(match[1])
      response = { id, ticket_no: `T-${id}`, title: `工单 ${id}`, status: 'PENDING_ACCEPTANCE', region_id: 1, priority: 'P2', fault_type: 'LAMP_OUT', evidences: [], rework_orders: [], repair_processes: [], dispatches: [{ ...dispatch(id - 2), status: completed && id === 5 ? 'COMPLETED' : 'ACCEPTED' }], acceptances: [], timeline: [] }
    } else if (url === '/auth/me') {
      response = { account: { id: 1, username: 'inspector', role_code: 'INSPECTOR' }, role_code: 'INSPECTOR', scope_authorizations: [{ account_id: 1, region_id: 1, scope_type: 'INSPECT', is_active: true, valid_from: '2000-01-01T00:00:00Z', valid_to: null }] }
    } else if (url === '/health') {
      response = { upload_limits: { max_files: 10, max_file_bytes: 100, ai_request_timeout_ms: 30000 } }
    } else if (config.method === 'get' && (url === '/dispatches/3' || url === '/dispatches/4')) {
      const id = Number(url.split('/').at(-1))
      response = { ...dispatch(id), status: completed && id === 3 ? 'COMPLETED' : 'ACCEPTED' }
    } else if (url === '/dispatches') {
      response = { items: [{ ...dispatch(3), status: completed ? 'COMPLETED' : 'ACCEPTED' }, dispatch(4)], total: 2, page: 1, page_size: 100 }
    } else if (config.method === 'post' && url.endsWith('/evidences')) {
      response = [{ id: 51 }]
    } else if (url === '/tickets/5/operation-fence') {
      response = { version: 1, epoch: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', generation: '7' }
    } else if (config.method === 'post' && url === '/tickets/5/acceptance') {
      const decision = (data as { decision: 'APPROVED' | 'REJECTED' }).decision
      response = { decision, ticket: { id: 5, status: decision === 'APPROVED' ? 'CLOSED' : 'REWORK_PENDING_DISPATCH' } }
    } else if (config.method === 'post' && url === '/dispatches/3/complete') {
      completed = true
      response = { dispatch: { ...dispatch(3), status: 'COMPLETED' }, ticket: { id: 5, status: 'PENDING_ACCEPTANCE' }, repair_process_id: 1, material_usage_ids: [] }
    } else {
      throw new Error(`Unexpected request ${config.method} ${url}`)
    }
    return { data: response, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
  }
}

function failEvidenceUpload(): void {
  const delegate = apiClient.defaults.adapter
  if (typeof delegate !== 'function') throw new Error('Expected the test adapter')
  apiClient.defaults.adapter = async config => {
    if (config.method !== 'post' || config.url !== '/tickets/5/evidences') return delegate(config)
    calls.push({ method: config.method, url: config.url, data: config.data })
    const data = { error: { code: 'VALIDATION_ERROR', message: '上传失败：仅工单 A', request_id: 'request-a' } }
    throw new AxiosError('upload failed', 'ERR_BAD_REQUEST', config, undefined, {
      data, status: 422, statusText: 'Unprocessable Entity', headers: new AxiosHeaders(), config,
    })
  }
}

async function open(path: string) {
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: '/repairs/:dispatchId', component: RepairDetailView },
    { path: '/tickets/:ticketId', component: TicketDetailView },
  ] })
  await router.push(path)
  const wrapper = mount(RouterView, { attachTo: document.body, global: { plugins: [pinia, router, ArcoVue], stubs: { transition: false } } })
  setConfirmContext(wrapper.vm.$.appContext)
  await flushPromises()
  return { router, wrapper }
}

type Page = Awaited<ReturnType<typeof open>>['wrapper']

async function selectFile(wrapper: Page, name: string) {
  const input = wrapper.get('input[type="file"]')
  expect(input.attributes('disabled')).toBeUndefined()
  Object.defineProperty(input.element, 'files', {
    configurable: true, value: [new File(['image'], name, { type: 'image/png' })],
  })
  await input.trigger('change')
  await flushPromises()
}

function clickButton(wrapper: Page, label: string) {
  const button = wrapper.findAll('button').find(item => item.text().includes(label))
  expect(button).toBeDefined()
  expect(button!.attributes('disabled')).toBeUndefined()
  return button!.trigger('click')
}

function expectOriginalUpload(type: string) {
  expect(uploads()).toHaveLength(1)
  expect(uploads()[0].url).toBe('/tickets/5/evidences')
  const data = uploads()[0].data as FormData
  expect(data.get('evidence_type')).toBe(type)
  expect(data.getAll('files').map(file => (file as File).name)).toEqual(['a.png'])
}

enableAutoUnmount(afterEach)
beforeEach(async () => {
  calls.length = 0
  installAdapter()
  vi.stubGlobal('matchMedia', (query: string) => ({ matches: false, media: query, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => true }))
  vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(() => [new DOMRect(0, 0, 100, 20)] as unknown as DOMRectList)
  vi.mocked(validateStaticImageFiles).mockReset().mockResolvedValue({ valid: true })
  const auth = useAuthStore(pinia)
  auth.clearSession()
  auth.token = 'test-session'
  useDispatchesStore(pinia).myDispatches = []
  await auth.loadMe()
})
afterEach(() => {
  useAuthStore(pinia).clearSession()
  apiClient.defaults.adapter = originalAdapter
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('confirmed evidence submissions keep their source', () => {
  it.each([
    ['/repairs/3', '/repairs/4', '上传维修照片', 'REPAIR_PHOTO'],
    ['/tickets/5', '/tickets/6', '立即上传', 'ACCEPTANCE_PHOTO'],
  ])('uploads the clicked selection after navigation from %s without mutating the new page', async (from, to, label, type) => {
    const { router, wrapper } = await open(from)
    if (type === 'REPAIR_PHOTO') {
      const reads = calls.filter(({ url }) => url?.startsWith('/dispatches') || url === '/tickets/5')
      expect(reads.map(({ url }) => url)).toEqual(['/dispatches/3', '/tickets/5'])
    }
    await selectFile(wrapper, 'a.png')
    const valid = pauseValidation()
    await clickButton(wrapper, label)
    expect(uploads()).toHaveLength(0)
    await router.push(to)
    await flushPromises()
    await selectFile(wrapper, 'b.png')
    valid()
    await flushPromises()
    expectOriginalUpload(type)
    expect(wrapper.text()).toContain('T-6')
    expect(wrapper.text()).toContain('b.png')
    expect(wrapper.text()).not.toContain('上传成功')
    expect(calls.filter(({ method }) => method === 'post')).toEqual(uploads())
  })

  it.each([
    ['/repairs/3', '上传维修照片'],
    ['/tickets/5', '立即上传'],
  ])('does not send a clicked upload after the session changes on %s', async (path, label) => {
    const { wrapper } = await open(path)
    await selectFile(wrapper, 'a.png')
    const valid = pauseValidation()
    await clickButton(wrapper, label)
    const auth = useAuthStore(pinia)
    auth.clearSession()
    auth.token = 'another-session'
    await auth.loadMe()
    valid()
    await flushPromises()
    expect(uploads()).toHaveLength(0)
  })

  it.each([false, true])('shows the original upload failure only on its originating view (navigated=%s)', async navigate => {
    const { router, wrapper } = await open('/tickets/5')
    failEvidenceUpload()
    await selectFile(wrapper, 'a.png')
    const valid = pauseValidation()
    await clickButton(wrapper, '立即上传')
    if (navigate) {
      await router.push('/tickets/6')
      await flushPromises()
      await selectFile(wrapper, 'b.png')
    }
    valid()
    await flushPromises()
    expectOriginalUpload('ACCEPTANCE_PHOTO')
    const banner = useErrorBannerStore(pinia).banner
    if (navigate) {
      expect(banner).toBeNull()
      expect(wrapper.text()).toContain('b.png')
      expect(wrapper.text()).not.toContain('上传失败')
    } else {
      expect(banner).toMatchObject({ httpStatus: 422, message: '上传失败：仅工单 A', requestId: 'request-a' })
      expect(wrapper.text()).toContain('a.png')
    }
  })

  it('rechecks original-ticket scope before sending a clicked upload', async () => {
    const { router, wrapper } = await open('/tickets/5')
    await selectFile(wrapper, 'a.png')
    const valid = pauseValidation()
    await clickButton(wrapper, '立即上传')
    await router.push('/tickets/6')
    await flushPromises()
    const auth = useAuthStore(pinia)
    auth.scopeAuthorizations = auth.scopeAuthorizations.map(scope => ({ ...scope, valid_to: '2001-01-01T00:00:00Z' }))
    valid()
    await flushPromises()
    expect(uploads()).toHaveLength(0)
    expect(wrapper.text()).toContain('T-6')
  })

  it('does not start uploads or acceptance before an approval has been confirmed', async () => {
    const { wrapper, router } = await open('/tickets/5')
    await selectFile(wrapper, 'a.png')
    await wrapper.get('[data-testid="accept-pass-btn"]').trigger('click')
    await wrapper.get('[data-testid="accept-submit-btn"]').trigger('click')
    const dialog = await vi.waitFor(() => {
      const item = document.querySelector('[role="dialog"][aria-label="确认验收通过"]')
      expect(item).not.toBeNull()
      return item!
    })
    expect(calls.filter(({ method }) => method === 'post')).toEqual([])
    const cancel = Array.from(dialog.querySelectorAll('button')).find(button => button.textContent?.trim() === '取消')
    expect(cancel).toBeDefined()
    cancel!.click()
    await vi.waitFor(() => expect(dialog.isConnected).toBe(false))
    await router.push('/tickets/6')
    await flushPromises()
    expect(calls.filter(({ method }) => method === 'post')).toEqual([])
    expect(wrapper.text()).toContain('T-6')
  })

  it.each(['APPROVED', 'REJECTED'] as const)('binds evidence to the confirmed %s acceptance of the original ticket', async decision => {
    const { router, wrapper } = await open('/tickets/5')
    const button = decision === 'APPROVED' ? 'accept-pass-btn' : 'accept-reject-btn'
    await wrapper.get(`[data-testid="${button}"]`).trigger('click')
    await wrapper.get('[data-testid="accept-comment-input"]').setValue('仅 A 的验收意见')
    await selectFile(wrapper, 'a.png')
    const valid = pauseValidation()
    await wrapper.get('[data-testid="accept-submit-btn"]').trigger('click')
    if (decision === 'APPROVED') {
      const confirm = await vi.waitFor(() => {
        const item = Array.from(document.querySelectorAll<HTMLButtonElement>('[role="dialog"][aria-label="确认验收通过"] button'))
          .find(button => button.textContent?.trim() === '确认通过')
        expect(item).toBeDefined()
        return item!
      })
      expect(calls.filter(({ method }) => method === 'post')).toEqual([])
      confirm.click()
    }
    await router.push('/tickets/6')
    await flushPromises()
    valid()
    await vi.waitFor(() => expect(calls.filter(({ url }) => url === '/tickets/5/acceptance')).toEqual([{
      method: 'post', url: '/tickets/5/acceptance', data: { decision, comment: '仅 A 的验收意见', evidence_ids: [51] },
    }]))
    await flushPromises()
    expectOriginalUpload('ACCEPTANCE_PHOTO')
    expect(wrapper.text()).toContain('T-6')
    expect(wrapper.text()).not.toContain(decision === 'APPROVED' ? '工单已关闭' : '已驳回返修')
  })

  it.each(['/repairs/4', '/tickets/6', null])('reconciles the confirmed repair after navigation via %s', async intermediate => {
    const { router, wrapper } = await open('/repairs/3')
    await wrapper.get('[data-testid="repair-arrival-checkin-btn"]').trigger('click')
    await wrapper.get('[data-testid="repair-safety-checkbox"] input').setValue(true)
    for (const id of ['power-isolated', 'voltage-verified-zero', 'insulation-intact', 'grounding-connected', 'ppe-worn']) {
      await wrapper.get(`[data-testid="repair-safety-item-${id}"] input`).setValue(true)
    }
    await wrapper.get('[data-testid="repair-safety-note-input"]').setValue('断电验电')
    await wrapper.get('[data-testid="repair-process-note-input"]').setValue('仅 A 的维修记录')
    await selectFile(wrapper, 'a.png')
    const valid = pauseValidation()
    await clickButton(wrapper, '提交维修完工')
    expect(completions()).toHaveLength(0)
    await router.push(intermediate ?? '/repairs/4')
    await flushPromises()
    if (intermediate) {
      await router.push('/repairs/3')
      await flushPromises()
      await wrapper.get('[data-testid="repair-process-note-input"]').setValue('新 A 的未提交内容')
      expect(wrapper.text()).toContain('无法现场处置 / 异常升级')
    }
    let releaseDetail!: () => void
    let releaseList!: () => void
    const delayedDetail = new Promise<void>(resolve => { releaseDetail = resolve })
    const delayedList = new Promise<void>(resolve => { releaseList = resolve })
    const delegate = apiClient.defaults.adapter
    if (typeof delegate !== 'function') throw new Error('Expected the test adapter')
    let holdDetail = Boolean(intermediate)
    apiClient.defaults.adapter = async config => {
      const result = await delegate(config)
      if (holdDetail && config.url === '/tickets/5') {
        holdDetail = false
        await delayedDetail
      }
      if (config.url === '/dispatches') await delayedList
      return result
    }
    if (intermediate) {
      await clickButton(wrapper, '刷新')
      await flushPromises()
      expect(holdDetail).toBe(false)
    }
    const callIndex = calls.length
    valid()
    await flushPromises()
    if (intermediate) expect(wrapper.get('[data-testid="repair-escalate-btn"]').attributes('disabled')).toBeDefined()
    releaseDetail()
    releaseList()
    await flushPromises()
    expectOriginalUpload('REPAIR_PHOTO')
    expect(completions()).toEqual([{ method: 'post', url: '/dispatches/3/complete', data: expect.objectContaining({ repair_summary: '仅 A 的维修记录', safety_note: '断电验电' }) }])
    expect(calls.indexOf(uploads()[0])).toBeLessThan(calls.indexOf(completions()[0]))
    const listReads = calls.filter(({ url }) => url === '/dispatches')
    expect(listReads).toHaveLength(1)
    expect(calls.indexOf(listReads[0])).toBeGreaterThan(calls.indexOf(completions()[0]))
    if (intermediate) {
      expect(wrapper.text()).toContain('T-5')
      const escalation = wrapper.get('[data-testid="repair-escalate-btn"]')
      expect(escalation.attributes('disabled')).toBeDefined()
      await escalation.trigger('click')
      expect(wrapper.find('[role="dialog"][aria-label="异常升级（转管理员人工复核）"]').isVisible()).toBe(false)
      const draft = wrapper.get('[data-testid="repair-process-note-input"]')
      expect((draft.element as HTMLTextAreaElement).value).toBe('新 A 的未提交内容')
    } else {
      expect(wrapper.text()).toContain('T-6')
    }
    expect(calls.slice(callIndex).filter(({ method, url }) => method === 'get' && url === '/tickets/5')).toHaveLength(intermediate ? 1 : 0)
    expect(calls.filter(({ method }) => method === 'post')).toEqual([...uploads(), ...completions()])
    expect(wrapper.text()).not.toContain('维修完工已提交')
  })
})
