import type { AxiosRequestConfig } from 'axios'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { can } from '../features/tickets/actions'
import { fetchAllPages } from '../shared/pagination'
import { formatConfidence, formatDateTime, formatFileSize, formatOverdueDuration, formatRepairDeadline, isDeadlinePast } from '../shared/format'
import { generateUuidV4, handleIdempotentError, isIdempotencyRequiredEndpoint, isValidIdempotencyKey, useIdempotentSubmit } from '../shared/idempotency'
import { MAX_UPLOAD_SIZE_BYTES, validateStaticImageFiles } from '../shared/upload'
import { analyzeAiCandidatesApi, cancelTicketApi, confirmTicketApi, createManualTicketJsonApi, createManualTicketMultipartApi, listTicketEvidencesApi, regradeTicketApi, uploadTicketEvidencesApi } from '../api/tickets'
import { acceptDispatchApi, completeDispatchApi, dispatchTicketApi, getDispatchCandidatesApi, getRepairProcessApi, listMaterialUsagesApi, listRepairProcessesApi, patchRepairProcessApi, reassignTicketApi, rejectDispatchApi } from '../api/dispatches'
import { getReworkOrderApi, listAcceptancesApi, listReworkOrdersApi, reviewResolveTicketApi, submitAcceptanceApi } from '../api/operations'
import { listRolesApi, loginApi, resetAccountPasswordApi } from '../api/auth'
import { createBusinessRuleVersionApi, listRegionsApi } from '../api/admin'
import { useAuthStore } from '../stores/auth'
import { pinia } from '../stores/pinia'

const client = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), patch: vi.fn(), delete: vi.fn() }))
vi.mock('@/shared/api', () => ({ apiClient: client }))

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers() })
beforeEach(() => { vi.resetAllMocks(); useAuthStore(pinia).sessionGeneration++ })

describe('idempotency', () => {
  it('generates a valid UUID when randomUUID is unavailable', () => {
    const getRandomValues = crypto.getRandomValues.bind(crypto)
    vi.stubGlobal('crypto', { getRandomValues })
    const key = generateUuidV4()
    expect(key).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/)
    expect(isValidIdempotencyKey(key)).toBe(true)
  })

  it('matches only required POST endpoints and validates key boundaries', () => {
    expect(isIdempotencyRequiredEndpoint('post', '/api/v1/tickets/42/confirm?x=1')).toBe(true)
    expect(isIdempotencyRequiredEndpoint('POST', '/dispatches/3/complete')).toBe(true)
    expect(isIdempotencyRequiredEndpoint('GET', '/tickets')).toBe(false)
    expect(isIdempotencyRequiredEndpoint('POST', '/tickets/foo/confirm')).toBe(false)
    expect(isIdempotencyRequiredEndpoint('POST', '/tickets/42/confirm/extra')).toBe(false)
    expect(isValidIdempotencyKey('a'.repeat(8))).toBe(true)
    expect(isValidIdempotencyKey('a'.repeat(128))).toBe(true)
    expect(isValidIdempotencyKey('a'.repeat(7))).toBe(false)
    expect(isValidIdempotencyKey('a'.repeat(129))).toBe(false)
    expect(isValidIdempotencyKey('invalid key')).toBe(false)
  })

  it('retains a failed key for retry, blocks concurrent submission and resets on success', async () => {
    const submitter = useIdempotentSubmit()
    let rejectRequest!: (reason: Error) => void
    const pending = submitter.run(() => new Promise<never>((_, reject) => { rejectRequest = reject }))
    const firstKey = submitter.currentKey.value
    expect(firstKey).toMatch(/^[A-Za-z0-9_-]{8,128}$/)
    await expect(submitter.run(async () => 1)).rejects.toThrow('SUBMIT_IN_PROGRESS')
    rejectRequest(new Error('network'))
    await expect(pending).rejects.toThrow('network')
    expect(submitter.isSubmitting.value).toBe(false)
    expect(submitter.currentKey.value).toBe(firstKey)
    await expect(submitter.run(async (key, replay) => { expect(key).toBe(firstKey); replay(); return 42 })).resolves.toBe(42)
    expect(submitter.lastReplayed.value).toBe(true)
    expect(submitter.currentKey.value).toBeNull()
  })

  it('resets only on payload conflict errors', () => {
    const submitter = { resetKey: vi.fn() }
    handleIdempotentError({ error: { code: 'IDEMPOTENCY_PAYLOAD_MISMATCH' } }, submitter)
    expect(submitter.resetKey).toHaveBeenCalledTimes(1)
    handleIdempotentError({ error: { code: 'DUPLICATE_ACTIVE_TICKET' } }, submitter)
    expect(submitter.resetKey).toHaveBeenCalledTimes(2)
    handleIdempotentError({ error: { code: 'VALIDATION_ERROR' } }, submitter)
    handleIdempotentError(null, submitter)
    expect(submitter.resetKey).toHaveBeenCalledTimes(2)
  })
})

describe('pagination, formatting and actions', () => {
  it('fetches remaining pages in order and propagates failures', async () => {
    const fetchPage = vi.fn(async (page: number, pageSize: number) => ({ items: page === 1 ? Array.from({ length: 100 }, (_, i) => i) : [page], total: 201, page, page_size: pageSize }))
    const result = await fetchAllPages(fetchPage)
    expect(fetchPage.mock.calls).toEqual([[1, 100], [2, 100], [3, 100]])
    expect(result).toEqual([...Array.from({ length: 100 }, (_, i) => i), 2, 3])
    const singlePage = vi.fn(async (page: number, page_size: number) => ({ items: [42], total: 1, page, page_size }))
    await expect(fetchAllPages(singlePage)).resolves.toEqual([42])
    expect(singlePage).toHaveBeenCalledTimes(1)
    expect(singlePage).toHaveBeenCalledWith(1, 100)
    const failure = new Error('page failed')
    await expect(fetchAllPages(async (page, page_size) => {
      if (page === 2) throw failure
      return { items: [1], total: 101, page, page_size }
    })).rejects.toBe(failure)
  })

  it('bounds requests across simultaneous page collections and preserves page order', async () => {
    let active = 0
    let maximum = 0
    const pending: Array<() => void> = []
    const fetchPage = async (page: number, page_size: number) => {
      active++
      maximum = Math.max(maximum, active)
      await new Promise<void>(resolve => pending.push(resolve))
      active--
      return { items: [page], total: 1000, page, page_size }
    }
    const results = Promise.all([fetchAllPages(fetchPage), fetchAllPages(fetchPage)])
    for (let i = 0; i < 20; i++) {
      await vi.waitFor(() => expect(pending.length).toBeGreaterThan(0))
      pending.pop()!()
    }
    expect(await results).toEqual([Array.from({ length: 10 }, (_, i) => i + 1), Array.from({ length: 10 }, (_, i) => i + 1)])
    expect(maximum).toBeLessThanOrEqual(5)
    expect(maximum).toBe(5)
  })

  it('formats missing, invalid and overdue values', () => {
    vi.useFakeTimers().setSystemTime(new Date('2025-01-01T12:00:00Z'))
    expect(formatDateTime(null)).toBe('—')
    expect(formatDateTime('bad date')).toBe('bad date')
    expect(formatRepairDeadline(null, 'AI_CANDIDATE_PENDING')).toBe('待巡查确认（确认后计算时限）')
    expect(isDeadlinePast('2025-01-01T11:00:00Z')).toBe(true)
    expect(isDeadlinePast('invalid')).toBe(false)
    expect(formatOverdueDuration('2025-01-01T10:35:00Z')).toBe('已超时 1 小时 25 分')
    expect(formatOverdueDuration('2025-01-01T11:41:00Z')).toBe('已超时 19 分钟')
    expect(formatOverdueDuration('2025-01-01T12:01:00Z')).toBe('')
    expect(formatConfidence(null)).toBe('—')
    expect(formatConfidence(undefined)).toBe('—')
    expect(formatConfidence('')).toBe('—')
    expect(formatConfidence('0.456')).toBe('45.6%')
    expect(formatConfidence('bad')).toBe('bad')
    expect(formatFileSize(1024)).toBe('1.0 KB')
    expect(formatFileSize(1048576)).toBe('1.00 MiB')
  })

  it('requires the proper role and status, including inspector ownership for cancellation', () => {
    const ticket = { status: 'PENDING_DISPATCH' as const, reporter_account_id: 7, region_id: 3 }
    const inspector = (id: number) => ({
      id,
      role_code: 'INSPECTOR' as const,
      scope_authorizations: [{
        id,
        account_id: id,
        region_id: 3,
        scope_type: 'INSPECT' as const,
        is_active: true,
        valid_from: '2025-01-01T00:00:00Z',
        valid_to: null,
        granted_by_account_id: null,
        remark: null,
        created_at: '2025-01-01T00:00:00Z',
      }],
    })
    const now = Date.parse('2025-01-02T00:00:00Z')
    expect(can('cancel', ticket, inspector(7), now)).toBe(true)
    expect(can('cancel', ticket, inspector(8), now)).toBe(false)
    expect(can('cancel', ticket, { id: 8, role_code: 'ADMIN' })).toBe(true)
    expect(can('dispatch', ticket, inspector(7), now)).toBe(false)
    expect(can('accept', ticket, { id: 7, role_code: 'TECHNICIAN' })).toBe(false)
    expect(can('cancel', null, { id: 7, role_code: 'ADMIN' })).toBe(false)
  })
})

describe('image validation', () => {
  const image = (bytes: number[], name = 'a.png', type = 'image/png') => new File([new Uint8Array(bytes)], name, { type })
  const png = [137, 80, 78, 71, 13, 10, 26, 10]
  const apng = [...png, 0, 0, 0, 8, 97, 99, 84, 76, 0, 0, 0, 2, 0, 0, 0, 0, 0xf3, 0x8d, 0x93, 0x70]
  const animatedWebp = [82, 73, 70, 70, 18, 0, 0, 0, 87, 69, 66, 80, 65, 78, 73, 77, 6, 0, 0, 0, 0, 0, 0, 0, 0, 0]

  it.each([
    ['JPEG with unknown MIME and no extension', [0xff, 0xd8, 0xff, 0x00], 'camera', ''],
    ['static WebP', [82, 73, 70, 70, 0, 0, 0, 0, 87, 69, 66, 80, 86, 80, 56, 32], 'camera.webp', 'image/webp'],
  ])('accepts %s after a successful decode', async (_description, bytes, name, mime) => {
    const close = vi.fn()
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 640, height: 480, close }))
    expect(await validateStaticImageFiles([image(bytes, name, mime)])).toEqual({ valid: true })
    expect(close).toHaveBeenCalledOnce()
  })

  it.each([
    ['short header', [0xff, 0xd8]],
    ['incomplete JPEG signature', [0xff, 0xd8, 0x00, 0x00]],
  ])('rejects %s without attempting image decode', async (_description, bytes) => {
    const decode = vi.fn()
    vi.stubGlobal('createImageBitmap', decode)
    expect(await validateStaticImageFiles([image(bytes, 'camera.jpg', 'image/jpeg')])).toMatchObject({ valid: false, code: 'UNSUPPORTED_IMAGE_FORMAT', fileIndex: 0 })
    expect(decode).not.toHaveBeenCalled()
  })

  it('rejects a decoded image with zero width and releases its bitmap', async () => {
    const close = vi.fn()
    vi.stubGlobal('createImageBitmap', vi.fn().mockResolvedValue({ width: 0, height: 480, close }))
    expect(await validateStaticImageFiles([image(png)])).toMatchObject({ valid: false, code: 'UNSUPPORTED_IMAGE_FORMAT', fileIndex: 0 })
    expect(close).toHaveBeenCalledOnce()
  })

  it('checks count and size before format', async () => {
    expect(await validateStaticImageFiles([])).toMatchObject({ valid: false, code: 'NO_FILES' })
    expect(await validateStaticImageFiles([], { allowEmpty: true })).toEqual({ valid: true })
    const tooLarge = new File([new Uint8Array(MAX_UPLOAD_SIZE_BYTES + 1)], 'bad.mp4', { type: 'video/mp4' })
    expect(await validateStaticImageFiles(Array(11).fill(tooLarge))).toMatchObject({ code: 'TOO_MANY_FILES' })
    expect(await validateStaticImageFiles([tooLarge])).toMatchObject({ code: 'IMAGE_SIZE_EXCEEDED', fileIndex: 0 })
  })

  it('rejects video containers, animated PNGs and unknown signatures', async () => {
    expect(await validateStaticImageFiles([image([0, 0, 0, 0, 102, 116, 121, 112])])).toMatchObject({ code: 'MEDIA_VIDEO_STREAM_FORBIDDEN' })
    const decode = vi.fn()
    vi.stubGlobal('createImageBitmap', decode)
    expect(await validateStaticImageFiles([image(apng)])).toMatchObject({ code: 'UNSUPPORTED_IMAGE_FORMAT', message: expect.stringContaining('多帧动图') })
    expect(decode).not.toHaveBeenCalled()
    expect(await validateStaticImageFiles([image([1, 2, 3, 4])])).toMatchObject({ code: 'UNSUPPORTED_IMAGE_FORMAT' })
  })

  it('rejects disguised video containers, animated WebP and mismatched file labels', async () => {
    const videoHeaders = [
      [0x1a, 0x45, 0xdf, 0xa3],
      [0x46, 0x4c, 0x56, 0x01],
      [82, 73, 70, 70, 0, 0, 0, 0, 65, 86, 73, 32],
    ]
    for (const bytes of videoHeaders) expect(await validateStaticImageFiles([image(bytes)])).toMatchObject({ code: 'MEDIA_VIDEO_STREAM_FORBIDDEN' })
    const decode = vi.fn()
    vi.stubGlobal('createImageBitmap', decode)
    expect(await validateStaticImageFiles([image(animatedWebp, 'a.webp', 'image/webp')])).toMatchObject({ code: 'UNSUPPORTED_IMAGE_FORMAT', message: expect.stringContaining('多帧动图') })
    expect(decode).not.toHaveBeenCalled()
    expect(await validateStaticImageFiles([image(png, 'a.png', 'text/plain')])).toMatchObject({ code: 'UNSUPPORTED_IMAGE_FORMAT' })
    expect(await validateStaticImageFiles([image(png, 'a.txt')])).toMatchObject({ code: 'UNSUPPORTED_IMAGE_FORMAT' })
    expect(await validateStaticImageFiles([image([])])).toMatchObject({ code: 'UNSUPPORTED_IMAGE_FORMAT', fileIndex: 0 })
  })

  it('falls back to Image decoding and revokes the object URL on success or failure', async () => {
    vi.stubGlobal('createImageBitmap', undefined)
    const revoke = vi.fn()
    const NativeUrl = URL
    vi.stubGlobal('URL', class extends NativeUrl { static createObjectURL() { return 'blob:test' }; static revokeObjectURL = revoke })
    let shouldFail = false
    vi.stubGlobal('Image', class {
      naturalWidth = 200
      naturalHeight = 100
      onload: (() => void) | null = null
      onerror: (() => void) | null = null
      set src(_value: string) { queueMicrotask(() => shouldFail ? this.onerror?.() : this.onload?.()) }
    })
    expect(await validateStaticImageFiles([image(png)])).toEqual({ valid: true })
    shouldFail = true
    expect(await validateStaticImageFiles([image(png)])).toMatchObject({ code: 'UNSUPPORTED_IMAGE_FORMAT' })
    expect(revoke).toHaveBeenCalledTimes(2)
    expect(revoke).toHaveBeenCalledWith('blob:test')
  })

  it('checks pixel limits and reports decode errors', async () => {
    const close = vi.fn()
    const bitmap = vi.fn().mockResolvedValueOnce({ width: 8000, height: 5000, close }).mockResolvedValueOnce({ width: 8001, height: 5000, close }).mockRejectedValueOnce(new Error('decode'))
    vi.stubGlobal('createImageBitmap', bitmap)
    expect(await validateStaticImageFiles([image(png)])).toEqual({ valid: true })
    expect(await validateStaticImageFiles([image(png)])).toMatchObject({ code: 'IMAGE_PIXEL_LIMIT_EXCEEDED', fileIndex: 0 })
    expect(await validateStaticImageFiles([image(png)])).toMatchObject({ code: 'UNSUPPORTED_IMAGE_FORMAT', fileIndex: 0 })
    expect(close).toHaveBeenCalledTimes(2)
  })
})

describe('API request modules', () => {
  const writeConfig = (key: string): AxiosRequestConfig => ({
    headers: { 'Idempotency-Key': key },
    sessionGeneration: useAuthStore(pinia).sessionGeneration,
  })
  const health = { data: { upload_limits: { max_file_bytes: 15 * 1024 * 1024, max_files: 10, ai_request_timeout_ms: 120000 } } }

  it('reports replayed ticket creation, confirmation, cancellation and regrading', async () => {
    const replay = vi.fn()
    client.post.mockResolvedValue({ data: { id: 5, status: 'PENDING_DISPATCH' }, status: 200, headers: { 'x-idempotent-replay': 'true' } })
    const create = { lighting_point_id: 2, fault_type: 'LAMP_OUT' as const, title: '路灯不亮' }
    await createManualTicketJsonApi(create, 'create-key', replay)
    expect(client.post).toHaveBeenLastCalledWith('/tickets', create, { headers: { 'Idempotency-Key': 'create-key' } })
    const confirm = { candidate_decisions: [], fault_type: 'LAMP_OUT' as const }
    await confirmTicketApi(5, confirm, writeConfig('confirm-key'), replay)
    expect(client.post).toHaveBeenLastCalledWith('/tickets/5/confirm', confirm, writeConfig('confirm-key'))
    client.post.mockResolvedValueOnce({ data: { id: 5, status: 'CANCELLED' }, status: 200, headers: { 'x-idempotent-replay': 'true' } })
    await cancelTicketApi(5, '重复上报', writeConfig('cancel-key'), replay)
    expect(client.post).toHaveBeenLastCalledWith('/tickets/5/cancel', { cancel_reason: '重复上报' }, writeConfig('cancel-key'))
    await regradeTicketApi(5, { priority: 'P1', reason: '影响交通' }, writeConfig('regrade-key'), replay)
    expect(client.post).toHaveBeenLastCalledWith('/tickets/5/regrade', { priority: 'P1', reason: '影响交通' }, writeConfig('regrade-key'))
    expect(replay).toHaveBeenCalledTimes(4)
  })

  it('reports replayed acceptance and manual-review requests', async () => {
    const replay = vi.fn()
    const ticket = { id: 5, status: 'CLOSED' }
    client.post
      .mockResolvedValueOnce({ data: { ticket }, status: 200, headers: { 'x-idempotent-replay': 'true' } })
      .mockResolvedValueOnce({ data: { id: 5, status: 'PENDING_DISPATCH' }, status: 200, headers: { 'x-idempotent-replay': 'true' } })
    await submitAcceptanceApi(5, { decision: 'APPROVED', evidence_ids: [9] }, writeConfig('accept-key'), replay)
    expect(client.post).toHaveBeenLastCalledWith('/tickets/5/acceptance', { decision: 'APPROVED', evidence_ids: [9] }, writeConfig('accept-key'))
    await reviewResolveTicketApi(5, { resolution: 'APPROVE_REASSIGN', reason: '需继续处理' }, writeConfig('review-key'), replay)
    expect(client.post).toHaveBeenLastCalledWith('/tickets/5/review-resolve', { resolution: 'APPROVE_REASSIGN', reason: '需继续处理' }, writeConfig('review-key'))
    expect(replay).toHaveBeenCalledTimes(2)
  })

  it('reports idempotent dispatch and reassignment replays while preserving the key and payload', async () => {
    const replay = vi.fn()
    const data = { id: 7, ticket_id: 5, ticket_status: 'DISPATCHED' }
    client.post
      .mockResolvedValueOnce({ data, status: 201, headers: { 'x-idempotent-replay': 'TRUE' } })
      .mockResolvedValueOnce({ data, status: 200, headers: { 'x-idempotent-replay': 'TRUE' } })
    const dispatch = { technician_account_id: 2, scope_authorization_id: 3, dispatch_mode: 'MANUAL' as const }
    await expect(dispatchTicketApi(5, dispatch, writeConfig('dispatch-key'), replay)).resolves.toEqual(data)
    expect(client.post).toHaveBeenLastCalledWith('/tickets/5/dispatch', dispatch, writeConfig('dispatch-key'))
    const reassignment = { technician_account_id: 4, scope_authorization_id: 6, reason: '改派', escalate: true }
    await expect(reassignTicketApi(5, reassignment, writeConfig('reassign-key'), replay)).resolves.toEqual(data)
    expect(client.post).toHaveBeenLastCalledWith('/tickets/5/reassign', reassignment, writeConfig('reassign-key'))
    expect(replay).toHaveBeenCalledTimes(2)
  })

  it('propagates a replayed repair completion with its safety checklist', async () => {
    const replay = vi.fn()
    const payload = { electrical_safety_checked: true, safety_checklist: { power_isolated: true, voltage_verified_zero: true, insulation_intact: true, grounding_connected: true, ppe_worn: true }, safety_note: '已断电', arrived_at: '2026-01-01T00:00:00Z', repair_summary: '更换灯具', materials: [] }
    client.post.mockResolvedValue({ data: { repair_process_id: 7 }, headers: { 'x-idempotent-replay': 'true' } })
    await completeDispatchApi(4, payload, 'complete-key', replay)
    expect(client.post).toHaveBeenCalledWith('/dispatches/4/complete', payload, { headers: { 'Idempotency-Key': 'complete-key' } })
    expect(replay).toHaveBeenCalledOnce()
  })

  it('addresses repair history and material usage with their filters', async () => {
    const data = { items: [], total: 0 }
    client.get.mockResolvedValue({ data })
    client.patch.mockResolvedValue({ data })
    const processFilters = { ticket_id: 5, technician_account_id: 2, page: 1 }
    await expect(listRepairProcessesApi(processFilters)).resolves.toEqual(data)
    expect(client.get).toHaveBeenLastCalledWith('/repair-processes', { params: processFilters })
    await getRepairProcessApi(7)
    expect(client.get).toHaveBeenLastCalledWith('/repair-processes/7')
    await patchRepairProcessApi(7, { safety_note: '检查完成' })
    expect(client.patch).toHaveBeenLastCalledWith('/repair-processes/7', { safety_note: '检查完成' })
    await listMaterialUsagesApi({ ticket_id: 5, repair_process_id: 7 })
    expect(client.get).toHaveBeenLastCalledWith('/material-usages', { params: { ticket_id: 5, repair_process_id: 7 } })
  })

  it('passes acceptance and rework filters and addresses the selected rework record', async () => {
    const result = { items: [], total: 0, page: 2, page_size: 10 }
    client.get.mockResolvedValue({ data: result })
    await expect(listAcceptancesApi({ ticket_id: 5, decision: 'REJECTED', page: 2, page_size: 10 })).resolves.toEqual(result)
    expect(client.get).toHaveBeenLastCalledWith('/acceptances', { params: { ticket_id: 5, decision: 'REJECTED', page: 2, page_size: 10 } })
    await listReworkOrdersApi({ ticket_id: 5, requires_manual_review: true })
    expect(client.get).toHaveBeenLastCalledWith('/rework-orders', { params: { ticket_id: 5, requires_manual_review: true } })
    await getReworkOrderApi(7)
    expect(client.get).toHaveBeenLastCalledWith('/rework-orders/7')
  })

  it('serializes AI and manual multipart fields and invokes replay callback', async () => {
    const file = new File(['x'], 'a.png', { type: 'image/png' })
    const replay = vi.fn()
    client.get.mockResolvedValueOnce(health)
    client.post.mockResolvedValue({ data: { id: 9 }, headers: { 'x-idempotent-replay': 'TRUE' } })
    await expect(analyzeAiCandidatesApi({ files: [file], lighting_point_id: 0, region_id: 2 }, 'key-1234', replay)).resolves.toEqual({ id: 9 })
    const [url, form, config] = client.post.mock.calls[0]
    expect(url).toBe('/tickets/ai-candidates')
    expect(form.getAll('files')).toEqual([file])
    expect(form.get('lighting_point_id')).toBe('0')
    expect(form.get('region_id')).toBe('2')
    expect(form.get('scene_lighting_hint')).toBe('auto')
    expect(client.get).toHaveBeenCalledWith('/health', { metaFlags: { skipGlobalErrorBanner: true, skipAuthRedirect: true } })
    expect(config).toEqual({ timeout: 120000, headers: { 'Idempotency-Key': 'key-1234' } })
    expect(replay).toHaveBeenCalledOnce()
    await createManualTicketMultipartApi({ lighting_point_id: 3, fault_type: 'OTHER', title: 'fault', safety_flag: false, facility_asset_id: null, files: [file] }, 'key-5678')
    const [manualUrl, manual, manualConfig] = client.post.mock.calls[1] as [string, FormData, unknown]
    expect(manualUrl).toBe('/tickets')
    expect(manualConfig).toEqual({ headers: { 'Idempotency-Key': 'key-5678' } })
    expect(manual.getAll('files')).toEqual([file])
    expect(manual.get('lighting_point_id')).toBe('3')
    expect(manual.get('fault_type')).toBe('OTHER')
    expect(manual.get('safety_flag')).toBe('false')
    expect(manual.has('facility_asset_id')).toBe(false)
    expect(manual.get('title')).toBe('fault')
  })

  it('passes action payloads and idempotency keys and propagates failures', async () => {
    const failure = new Error('offline')
    client.post
      .mockResolvedValueOnce({ data: { id: 5, status: 'CANCELLED' }, status: 200, headers: {} })
      .mockResolvedValueOnce({ data: { id: 2 }, headers: {} })
    await cancelTicketApi(5, 'reason', writeConfig('key-1234'))
    expect(client.post).toHaveBeenNthCalledWith(1, '/tickets/5/cancel', { cancel_reason: 'reason' }, writeConfig('key-1234'))
    await acceptDispatchApi(6, 'key-5678')
    expect(client.post).toHaveBeenNthCalledWith(2, '/dispatches/6/accept', {}, { headers: { 'Idempotency-Key': 'key-5678' } })
    client.post.mockRejectedValueOnce(failure)
    await expect(rejectDispatchApi(7, 'busy', 'reject-key')).rejects.toBe(failure)
    expect(client.post).toHaveBeenNthCalledWith(3, '/dispatches/7/reject', { reject_reason: 'busy' }, { headers: { 'Idempotency-Key': 'reject-key' } })
    expect(client.post).toHaveBeenCalledTimes(3)
  })

  it('preserves special review evidence and dispatch error-banner options', async () => {
    client.post.mockResolvedValue({ data: { id: 2, status: 'CLOSED' }, status: 200, headers: {} })
    client.get.mockResolvedValue({ data: { candidates: [] } })
    const payload = { resolution: 'SPECIAL_CLOSE' as const, reason: 'reason', urged_at: '2025-01-01T00:00:00Z', urged_unit: 'unit', urge_evidence_ids: [3] }
    await reviewResolveTicketApi(2, payload, writeConfig('key-1234'))
    expect(client.post).toHaveBeenCalledWith('/tickets/2/review-resolve', payload, writeConfig('key-1234'))
    await getDispatchCandidatesApi(2, true)
    expect(client.get).toHaveBeenCalledWith('/tickets/2/dispatch-candidates', { metaFlags: { skipGlobalErrorBanner: true } })
  })

  it('unwraps both evidence and roles response shapes and sends evidence form', async () => {
    client.get.mockResolvedValueOnce({ data: [{ id: 1 }] }).mockResolvedValueOnce({ data: { items: [{ id: 2 }] } }).mockResolvedValueOnce({ data: { items: [{ id: 3 }] } })
    expect(await listTicketEvidencesApi(7)).toEqual([{ id: 1 }])
    expect(await listTicketEvidencesApi(7)).toEqual([{ id: 2 }])
    expect(await listRolesApi()).toEqual([{ id: 3 }])
    client.get.mockResolvedValueOnce(health)
    client.post.mockResolvedValue({ data: { evidences: [{ id: 4 }] } })
    const file = new File(['x'], 'x.png')
    expect(await uploadTicketEvidencesApi(7, [file], 'INSPECTION_PHOTO')).toEqual([{ id: 4 }])
    const form = client.post.mock.calls[0][1] as FormData
    expect(form.getAll('files')).toEqual([file])
    expect(form.get('evidence_type')).toBe('INSPECTION_PHOTO')
  })

  it('sends auth options, region defaults and business rule version payload', async () => {
    client.post.mockResolvedValue({ data: { id: 1 } })
    client.get.mockResolvedValue({ data: { items: [{ id: 2 }] } })
    await loginApi({ username: 'user', password: 'secret' })
    expect(client.post).toHaveBeenCalledWith('/auth/login', { username: 'user', password: 'secret' }, { metaFlags: { skipGlobalErrorBanner: true, skipAuthRedirect: true } })
    await resetAccountPasswordApi(3, 'new')
    expect(client.post).toHaveBeenCalledWith('/accounts/3/reset-password', { new_password: 'new' })
    expect(await listRegionsApi()).toEqual([{ id: 2 }])
    expect(client.get).toHaveBeenCalledWith('/regions', { params: { flat: true } })
    const payload = { rule_code: 'sla_policy' as const, rule_value: { hours: 4 } }
    await createBusinessRuleVersionApi(payload)
    expect(client.post).toHaveBeenCalledWith('/business-rules', payload)
  })
})
