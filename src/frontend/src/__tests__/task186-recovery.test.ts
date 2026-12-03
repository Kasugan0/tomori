import { webcrypto } from 'node:crypto'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AxiosError, AxiosHeaders, type AxiosAdapter, type InternalAxiosRequestConfig } from 'axios'
import { createMemoryHistory, createRouter } from 'vue-router'
import { apiClient } from '@/shared/api'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { pinia } from '@/stores/pinia'
import { useTicketsStore } from '@/stores/tickets'

const originalAdapter = apiClient.defaults.adapter
const epoch = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
const dispatchPayload = { technician_account_id: 7, scope_authorization_id: 11, dispatch_mode: 'MANUAL' as const, remark: '原备注' }
const reassignPayload = { technician_account_id: 8, scope_authorization_id: 12, reason: '原原因', escalate: true }
type Attempt = { url: string; key: string; payload: unknown }
let attempts: Attempt[]

function response(config: InternalAxiosRequestConfig, data: unknown, status = 200) {
  return { config, data, status, statusText: status === 201 ? 'Created' : 'OK', headers: new AxiosHeaders() }
}

function mockTicketRequests(adapter: AxiosAdapter) {
  apiClient.defaults.adapter = async config => {
    if (config.method === 'get' && /^\/tickets\/\d+\/operation-fence$/.test(config.url ?? '')) {
      return response(config, { version: 1, epoch, generation: '7' })
    }
    return adapter(config)
  }
}

function recordAttempt(config: InternalAxiosRequestConfig) {
  const key = config.headers.get('Idempotency-Key')
  expect(key).toMatch(/^[a-f0-9]{64}$/)
  attempts.push({ url: config.url!, key: String(key), payload: JSON.parse(String(config.data)) })
}

async function loadAccount(id: number) {
  const auth = useAuthStore(pinia)
  const adapter = apiClient.defaults.adapter
  apiClient.defaults.adapter = async config => {
    expect(config.url).toBe('/auth/me')
    return response(config, {
      account: { id, username: `account-${id}`, role_code: 'ADMIN' }, role_code: 'ADMIN', scope_authorizations: [],
    })
  }
  try {
    auth.token = `token-${id}`
    await auth.loadMe()
  } finally {
    apiClient.defaults.adapter = adapter
  }
}

function ticket(id: number) {
  return { id, status: 'IN_REPAIR', priority: 'P2', evidences: [], rework_orders: [], repair_processes: [], dispatches: [], acceptances: [], timeline: [] }
}

function rejection(config: InternalAxiosRequestConfig, status: number, code: string) {
  return new AxiosError<unknown>('Rejected', undefined, config, undefined, {
    config, status, statusText: 'Rejected', headers: new AxiosHeaders({ 'x-request-id': 'req-1' }),
    data: { error: { code, message: 'Rejected', message_key: 'error.rejected', timestamp: '2026-01-01T00:00:00Z', details: null, request_id: 'req-1' } },
  })
}

type IntentKind = 'dispatch' | 'reassign' | 'acceptance' | 'regrade' | 'reviewResolve' | 'confirm' | 'cancel'
function start(kind: IntentKind) {
  const store = useTicketsStore(pinia)
  switch (kind) {
    case 'dispatch': return store.dispatch(5, dispatchPayload)
    case 'reassign': return store.reassign(5, reassignPayload)
    case 'acceptance': return store.submitAcceptance(5, { decision: 'APPROVED', evidence_ids: [41] })
    case 'regrade': return store.regrade(5, { priority: 'P1', reason: '原因' })
    case 'reviewResolve': return store.reviewResolve(5, { resolution: 'APPROVE_REASSIGN', reason: '原因' })
    case 'confirm': return store.confirm(5, { candidate_decisions: [], fault_type: 'LAMP_OUT' })
    case 'cancel': return store.cancel(5, '原因')
  }
}

beforeEach(async () => {
  attempts = []
  useAuthStore(pinia).clearSession()
  sessionStorage.clear()
  vi.stubGlobal('crypto', webcrypto)
  await loadAccount(1)
  mockTicketRequests(async config => {
    if (config.method === 'get') return response(config, ticket(Number(config.url?.split('/').pop())))
    recordAttempt(config)
    throw new AxiosError('Response lost', 'ERR_NETWORK', config)
  })
})

afterEach(() => {
  apiClient.defaults.adapter = originalAdapter
  useAuthStore(pinia).clearSession()
  useErrorBannerStore(pinia).clear()
  sessionStorage.clear()
  vi.unstubAllGlobals()
})

describe('ticket intent recovery', () => {
  it.each(['dispatch', 'reassign'] as const)('protects an unknown %s across routes and retries its original payload and key', async kind => {
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/dispatch', component: { template: '<div />' } },
      { path: '/tickets/:id', component: { template: '<div />' } },
    ] })
    await router.push('/dispatch')
    const store = useTicketsStore(pinia)
    const payload = kind === 'dispatch' ? { ...dispatchPayload } : { ...reassignPayload }
    const initial = kind === 'dispatch'
      ? store.dispatch(5, payload as typeof dispatchPayload)
      : store.reassign(5, payload as typeof reassignPayload)
    await expect(initial).rejects.toBeDefined()
    const { key } = attempts[0]
    expect(store.ticketIntents[5]).toMatchObject({ kind, phase: 'unknown', key, payload })

    await router.push('/tickets/5')
    await store.fetchDetail(5)
    expect(useTicketsStore(pinia).ticketIntents[5]?.phase).toBe('unknown')
    await expect(store.dispatch(5, dispatchPayload)).rejects.toThrow('TICKET_INTENT_PENDING')
    await expect(store.reassign(5, reassignPayload)).rejects.toThrow('TICKET_INTENT_PENDING')
    await expect(store.updateDraft(5, { title: 'changed' })).rejects.toThrow('TICKET_INTENT_PENDING')
    expect(attempts).toHaveLength(1)

    if ('remark' in payload) payload.remark = '修改后的备注'
    else payload.reason = '修改后的原因'
    mockTicketRequests(async config => {
      if (config.method === 'get') return response(config, ticket(5))
      recordAttempt(config)
      return response(config, { ticket_id: 5, ticket_status: 'IN_REPAIR' }, kind === 'dispatch' ? 201 : 200)
    })
    await store.retryTicketIntent(5)
    expect(attempts).toEqual([
      { url: `/tickets/5/${kind}`, key, payload: kind === 'dispatch' ? dispatchPayload : reassignPayload },
      { url: `/tickets/5/${kind}`, key, payload: kind === 'dispatch' ? dispatchPayload : reassignPayload },
    ])
    expect(store.ticketIntents[5]).toBeUndefined()
  })

  it.each([
    ['dispatch', 422, 'DISPATCH_TECHNICIAN_NOT_ELIGIBLE'],
    ['reassign', 422, 'TECHNICIAN_OVERLOADED'],
    ['acceptance', 403, 'FORBIDDEN_REGION_SCOPE'],
    ['regrade', 422, 'INVALID_STATE_TRANSITION'],
    ['reviewResolve', 422, 'INVALID_STATE_TRANSITION'],
    ['confirm', 409, 'DUPLICATE_ACTIVE_TICKET'],
    ['cancel', 422, 'INVALID_STATE_TRANSITION'],
    ['dispatch', 400, 'IDEMPOTENCY_KEY_REQUIRED'],
    ['dispatch', 403, 'FORBIDDEN_ROLE'],
    ['dispatch', 404, 'RESOURCE_NOT_FOUND'],
    ['dispatch', 422, 'VALIDATION_ERROR'],
  ] as const)('releases the first %s intent after a matching standard %s %s response', async (kind, status, code) => {
    mockTicketRequests(async config => {
      recordAttempt(config)
      throw rejection(config, status, code)
    })
    await expect(start(kind)).rejects.toMatchObject({ httpStatus: status, standardResponse: true, error: { code } })
    expect(attempts).toHaveLength(1)
    expect(useTicketsStore(pinia).ticketIntents[5]).toBeUndefined()
    expect(useTicketsStore(pinia).recoverableOperations[5]).toBeUndefined()
  })

  it.each([
    ['dispatch', 409, 'DISPATCH_TECHNICIAN_NOT_ELIGIBLE'],
    ['regrade', 422, 'DISPATCH_TECHNICIAN_NOT_ELIGIBLE'],
    ['cancel', 409, 'DUPLICATE_ACTIVE_TICKET'],
  ] as const)('keeps %s unknown for disallowed %s %s', async (kind, status, code) => {
    mockTicketRequests(async config => {
      recordAttempt(config)
      throw rejection(config, status, code)
    })
    await expect(start(kind)).rejects.toMatchObject({ httpStatus: status, standardResponse: true, error: { code } })
    expect(attempts).toHaveLength(1)
    expect(useTicketsStore(pinia).ticketIntents[5]).toMatchObject({ kind, phase: 'unknown', key: attempts[0].key })
  })

  it.each(['network', 'missing request id', 'missing envelope', 'synthetic error object', 'synthetic 4xx', 'details array', 'missing message key', 'missing timestamp', 'missing details', 'mismatched status', 'mismatched request id'] as const)(
    'keeps an intent unknown for %s', async failure => {
      const store = useTicketsStore(pinia)
      mockTicketRequests(async config => {
        recordAttempt(config)
        if (failure === 'network') throw new AxiosError('Lost', 'ERR_NETWORK', config)
        if (failure === 'synthetic error object') throw { httpStatus: 422, error: { code: 'DISPATCH_TECHNICIAN_NOT_ELIGIBLE', message: 'Rejected', request_id: 'req-1' } }
        if (failure === 'synthetic 4xx') throw new AxiosError('Rejected', undefined, config, undefined, {
          config, data: {}, status: 422, statusText: 'Rejected', headers: new AxiosHeaders(),
        })
        if (failure === 'details array' || failure === 'missing message key' || failure === 'missing timestamp' || failure === 'missing details') {
          const error = rejection(config, 422, 'DISPATCH_TECHNICIAN_NOT_ELIGIBLE')
          const payload: Record<string, unknown> = { code: 'DISPATCH_TECHNICIAN_NOT_ELIGIBLE', message: 'Rejected', message_key: 'error.rejected', timestamp: '2026-01-01T00:00:00Z', details: null, request_id: 'req-1' }
          if (failure === 'details array') payload.details = []
          if (failure === 'missing message key') delete payload.message_key
          if (failure === 'missing timestamp') delete payload.timestamp
          if (failure === 'missing details') delete payload.details
          error.response!.data = { error: payload }
          throw error
        }
        if (failure === 'mismatched status') throw rejection(config, 409, 'DISPATCH_TECHNICIAN_NOT_ELIGIBLE')
        if (failure === 'mismatched request id') {
          const error = rejection(config, 422, 'DISPATCH_TECHNICIAN_NOT_ELIGIBLE')
          error.response!.headers = new AxiosHeaders({ 'x-request-id': 'different-request' })
          throw error
        }
        const error = { code: 'DISPATCH_TECHNICIAN_NOT_ELIGIBLE', message: 'Rejected', message_key: 'error.rejected', timestamp: '2026-01-01T00:00:00Z', details: null, ...(failure === 'missing request id' ? {} : { request_id: 'req-1' }) }
        throw new AxiosError('Rejected', undefined, config, undefined, {
          config, data: failure === 'missing envelope' ? error : { error }, status: 422, statusText: 'Rejected', headers: new AxiosHeaders(),
        })
      })
      await expect(store.dispatch(5, dispatchPayload)).rejects.toBeDefined()
      const { key } = attempts[0]
      expect(store.ticketIntents[5]).toMatchObject({ kind: 'dispatch', phase: 'unknown', key, payload: dispatchPayload })
      await expect(store.reassign(5, reassignPayload)).rejects.toThrow('TICKET_INTENT_PENDING')
    },
  )

  it('keeps an unknown intent after a subsequent structured 422 response', async () => {
    const store = useTicketsStore(pinia)
    await expect(store.dispatch(5, dispatchPayload)).rejects.toBeDefined()
    const { key } = attempts[0]
    mockTicketRequests(async config => {
      recordAttempt(config)
      throw rejection(config, 422, 'DISPATCH_TECHNICIAN_NOT_ELIGIBLE')
    })
    await expect(store.retryTicketIntent(5)).rejects.toMatchObject({
      httpStatus: 422, standardResponse: true, error: { code: 'DISPATCH_TECHNICIAN_NOT_ELIGIBLE' },
    })
    expect(store.ticketIntents[5]).toMatchObject({ kind: 'dispatch', phase: 'unknown', key, payload: dispatchPayload })
    expect(attempts).toEqual([
      { url: '/tickets/5/dispatch', key, payload: dispatchPayload },
      { url: '/tickets/5/dispatch', key, payload: dispatchPayload },
    ])
  })

  it('allows only one retry in flight and keeps the intent after another lost response', async () => {
    const store = useTicketsStore(pinia)
    await expect(store.dispatch(5, dispatchPayload)).rejects.toBeDefined()
    let rejectRetry!: (error: Error) => void
    mockTicketRequests(config => new Promise((_resolve, reject) => {
      rejectRetry = reject
      recordAttempt(config)
    }))
    const retry = store.retryTicketIntent(5)
    expect(store.ticketIntents[5]?.phase).toBe('inFlight')
    expect(() => store.retryTicketIntent(5)).toThrow('TICKET_INTENT_NOT_RETRYABLE')
    await expect(store.reassign(5, reassignPayload)).rejects.toThrow('TICKET_INTENT_PENDING')
    await vi.waitFor(() => expect(attempts).toHaveLength(2))
    rejectRetry(new Error('lost again'))
    await expect(retry).rejects.toBeDefined()
    expect(store.ticketIntents[5]).toMatchObject({ phase: 'unknown', key: attempts[0].key, payload: dispatchPayload })
    expect(attempts[1]).toEqual(attempts[0])
  })

  it('keeps different tickets independent while one intent is unknown', async () => {
    const store = useTicketsStore(pinia)
    await expect(store.dispatch(5, dispatchPayload)).rejects.toBeDefined()
    await expect(store.reassign(6, reassignPayload)).rejects.toBeDefined()
    const [first, second] = attempts
    expect(first.key).not.toBe(second.key)
    expect(store.ticketIntents[5]).toMatchObject({ kind: 'dispatch', phase: 'unknown', key: first.key })
    expect(store.ticketIntents[6]).toMatchObject({ kind: 'reassign', phase: 'unknown', key: second.key })
    mockTicketRequests(async config => {
      if (config.method === 'get') return response(config, ticket(6))
      recordAttempt(config)
      return response(config, { ticket_id: 6, ticket_status: 'IN_REPAIR' })
    })
    await store.retryTicketIntent(6)
    expect(store.ticketIntents[6]).toBeUndefined()
    expect(attempts).toEqual([first, second, second])
    expect(store.ticketIntents[5]).toMatchObject({ phase: 'unknown', key: first.key })
    await expect(store.dispatch(5, dispatchPayload)).rejects.toThrow('TICKET_INTENT_PENDING')
  })

  it.each([403, 409])('preserves acceptance evidence after an unknown outcome and a %s retry, then clears it on success', async status => {
    const store = useTicketsStore(pinia)
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/tickets/:id', component: { template: '<div />' } },
      { path: '/dispatch', component: { template: '<div />' } },
    ] })
    let detailReads = 0
    let acceptanceAttempts = 0
    mockTicketRequests(async config => {
      if (config.url === '/health') return response(config, { upload_limits: { max_file_bytes: 1000, max_files: 10, ai_request_timeout_ms: 1000 } })
      if (config.url === '/tickets/5/evidences') return response(config, [{ id: 41 }, { id: 42 }])
      if (config.method === 'get') {
        detailReads++
        return response(config, ticket(5))
      }
      recordAttempt(config)
      acceptanceAttempts++
      if (acceptanceAttempts === 1) throw new AxiosError('Response lost', 'ERR_NETWORK', config)
      if (acceptanceAttempts === 2) throw new AxiosError('Rejected', undefined, config, undefined, {
        config, data: { error: { code: 'REJECTED', message: 'Rejected' } }, status, statusText: 'Rejected', headers: new AxiosHeaders(),
      })
      return response(config, { ticket: ticket(5), acceptance: { id: 10 } })
    })
    await router.push('/tickets/5')
    await store.uploadEvidence(5, [new File(['photo'], 'photo.jpg', { type: 'image/jpeg' })], 'ACCEPTANCE_PHOTO', 'acceptance')
    expect(store.getUploadedEvidence(5, 'acceptance')).toEqual([41, 42])
    const payload = { decision: 'APPROVED' as const, comment: '验收通过', evidence_ids: [...store.getUploadedEvidence(5, 'acceptance')] }
    await expect(store.submitAcceptance(5, payload)).rejects.toBeDefined()
    const { key } = attempts[0]
    expect(store.ticketIntents[5]).toMatchObject({ kind: 'acceptance', phase: 'unknown', key, payload: { ...payload, evidence_ids: [41, 42] } })
    expect(store.getUploadedEvidence(5, 'acceptance')).toEqual([41, 42])
    payload.evidence_ids.splice(0, 2, 99)
    await router.push('/dispatch')
    await router.push('/tickets/5')
    await expect(store.retryTicketIntent(5)).rejects.toBeDefined()
    expect(store.ticketIntents[5]).toMatchObject({ kind: 'acceptance', phase: 'unknown', key, payload: { decision: 'APPROVED', comment: '验收通过', evidence_ids: [41, 42] } })
    expect(store.getUploadedEvidence(5, 'acceptance')).toEqual([41, 42])
    const readsBeforeSuccess = detailReads
    await store.retryTicketIntent(5)
    const original = { url: '/tickets/5/acceptance', key, payload: { decision: 'APPROVED', comment: '验收通过', evidence_ids: [41, 42] } }
    expect(attempts).toEqual([original, original, original])
    expect(store.ticketIntents[5]).toBeUndefined()
    expect(store.getUploadedEvidence(5, 'acceptance')).toEqual([])
    expect(detailReads).toBe(readsBeforeSuccess + 1)
    expect(store.detail?.id).toBe(5)
  })

  it.each(['regrade', 'reviewResolve'] as const)('recovers %s across routes with its original request', async kind => {
    const store = useTicketsStore(pinia)
    const router = createRouter({ history: createMemoryHistory(), routes: [
      { path: '/tickets/:id', component: { template: '<div />' } },
      { path: '/dispatch', component: { template: '<div />' } },
    ] })
    let reads = 0
    mockTicketRequests(async config => {
      if (config.url === '/health') return response(config, { upload_limits: { max_file_bytes: 1000, max_files: 10, ai_request_timeout_ms: 1000 } })
      if (config.url === '/tickets/5/evidences') return response(config, [{ id: 51 }])
      if (config.method === 'get') {
        reads++
        return response(config, ticket(5))
      }
      recordAttempt(config)
      if (attempts.length === 1) throw new AxiosError('Response lost', 'ERR_NETWORK', config)
      return response(config, ticket(5))
    })
    await router.push('/tickets/5')
    if (kind === 'reviewResolve') {
      await store.uploadEvidence(5, [new File(['photo'], 'urge.jpg', { type: 'image/jpeg' })], 'ACCEPTANCE_PHOTO', 'urge')
      expect(store.getUploadedEvidence(5, 'urge')).toEqual([51])
    }
    const regrade = { priority: 'P1' as const, reason: '原调级原因' }
    const review = { resolution: 'SPECIAL_CLOSE' as const, reason: '原复核原因', urged_at: '2026-01-01T00:00:00Z', urged_unit: '维修单位', urge_evidence_ids: [51] }
    const originalPayload = kind === 'regrade' ? { ...regrade } : { ...review, urge_evidence_ids: [...review.urge_evidence_ids] }
    const initial = kind === 'regrade' ? store.regrade(5, regrade) : store.reviewResolve(5, review)
    await expect(initial).rejects.toBeDefined()
    const { key } = attempts[0]
    expect(store.ticketIntents[5]).toMatchObject({ kind, phase: 'unknown', key, payload: originalPayload })
    if (kind === 'reviewResolve') expect(store.getUploadedEvidence(5, 'urge')).toEqual([51])
    regrade.reason = '修改调级原因'
    review.reason = '修改复核原因'
    review.urge_evidence_ids.push(99)
    await router.push('/dispatch')
    await router.push('/tickets/5')
    expect(useTicketsStore(pinia).ticketIntents[5]).toMatchObject({ kind, phase: 'unknown', key, payload: originalPayload })
    const readsBeforeRetry = reads
    await store.retryTicketIntent(5)
    const original = { url: `/tickets/5/${kind === 'regrade' ? 'regrade' : 'review-resolve'}`, key, payload: originalPayload }
    expect(attempts).toEqual([original, original])
    expect(store.ticketIntents[5]).toBeUndefined()
    expect(reads).toBe(readsBeforeRetry + 1)
    if (kind === 'reviewResolve') expect(store.getUploadedEvidence(5, 'urge')).toEqual([])
  })

  it('does not let an old session response overwrite a new session intent', async () => {
    const store = useTicketsStore(pinia)
    let rejectOld!: (error: Error) => void
    mockTicketRequests(config => new Promise((_resolve, reject) => {
      rejectOld = reject
      recordAttempt(config)
    }))
    const old = store.dispatch(5, dispatchPayload)
    const oldRejected = expect(old).rejects.toBeDefined()
    await vi.waitFor(() => expect(attempts).toHaveLength(1))
    useAuthStore(pinia).clearSession()
    expect(store.ticketIntents[5]).toBeUndefined()
    await loadAccount(2)
    mockTicketRequests(async config => {
      recordAttempt(config)
      throw new AxiosError('New response lost', 'ERR_NETWORK', config)
    })
    await expect(store.reassign(5, reassignPayload)).rejects.toBeDefined()
    expect(attempts).toHaveLength(2)
    rejectOld(new Error('old response lost'))
    await oldRejected
    expect(store.ticketIntents[5]).toMatchObject({ kind: 'reassign', phase: 'unknown', key: attempts[1].key, payload: reassignPayload })
  })
})
