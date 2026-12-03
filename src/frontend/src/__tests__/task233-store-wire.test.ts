/// <reference types="node" />
// @vitest-environment jsdom
import { createHash, webcrypto } from 'node:crypto'
import { AxiosError, AxiosHeaders, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { apiClient } from '@/shared/api'
import type { AccountOut, RoleCode } from '@/shared/types'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { pinia } from '@/stores/pinia'
import { useTicketsStore } from '@/stores/tickets'

const ticketId = 5
const ownerId = 37
const otherOwnerId = 82
const epoch = '3e3520dc-50a8-4736-a6c6-0f987e283865'
const generation = '9007199254740993'
const nextGeneration = '9007199254740994'
const timestamp = '2026-01-01T00:00:00Z'
const detailUrl = `/tickets/${ticketId}`
const fenceUrl = `${detailUrl}/operation-fence`
const detail = { id: ticketId, status: 'IN_REPAIR', priority: 'P2' }
const originalAdapter = apiClient.defaults.adapter
const dispatchPayload = { technician_account_id: 7, scope_authorization_id: 11, dispatch_mode: 'MANUAL', remark: '现场断电' } as const
const reassignPayload = { technician_account_id: 8, scope_authorization_id: 12, reason: '原人员请假', escalate: true } as const
const regradePayload = { priority: 'P1', reason: '影响交通' } as const
const confirmPayload = { candidate_decisions: [], fault_type: 'LAMP_OUT', title: '北路灯杆故障' } as const
const reviewPayload = { resolution: 'SPECIAL_CLOSE', reason: '原复核原因', urged_at: timestamp, urged_unit: '维修单位', urge_evidence_ids: [51] } as const
const acceptancePayload = { decision: 'APPROVED', comment: '验收通过', evidence_ids: [41] } as const

type Store = ReturnType<typeof useTicketsStore>
type Descriptor = Store['recoverableOperations'][number]
type Request = InternalAxiosRequestConfig

const writes = [
  { kind: 'dispatch', slug: 'dispatch', wireKind: 'dispatch', role: 'ADMIN', body: dispatchPayload,
    status: 201, result: { id: 101, ticket_id: ticketId, ticket_status: 'DISPATCHED' },
    send: (store: Store) => store.dispatch(ticketId, dispatchPayload) },
  { kind: 'reassign', slug: 'reassign', wireKind: 'reassign', role: 'ADMIN', body: reassignPayload,
    status: 200, result: { id: 102, ticket_id: ticketId, ticket_status: 'IN_REPAIR' },
    send: (store: Store) => store.reassign(ticketId, reassignPayload) },
  { kind: 'acceptance', slug: 'acceptance', wireKind: 'acceptance', role: 'INSPECTOR', body: acceptancePayload,
    status: 200, result: { acceptance_id: 103, decision: 'APPROVED', ticket: { ...detail, status: 'CLOSED' }, rework_order: null },
    send: (store: Store) => store.submitAcceptance(ticketId, { ...acceptancePayload, evidence_ids: [41] }) },
  { kind: 'regrade', slug: 'regrade', wireKind: 'regrade', role: 'ADMIN', body: regradePayload,
    status: 200, result: { ...detail, priority: 'P1' },
    send: (store: Store) => store.regrade(ticketId, regradePayload) },
  { kind: 'reviewResolve', slug: 'review-resolve', wireKind: 'review_resolve', role: 'ADMIN', body: reviewPayload,
    status: 200, result: { ...detail, status: 'CLOSED' },
    send: (store: Store) => store.reviewResolve(ticketId, { ...reviewPayload, urge_evidence_ids: [51] }) },
  { kind: 'confirm', slug: 'confirm', wireKind: 'confirm', role: 'INSPECTOR', body: confirmPayload,
    status: 200, result: { ...detail, status: 'PENDING_DISPATCH' },
    send: (store: Store) => store.confirm(ticketId, { ...confirmPayload, candidate_decisions: [] }) },
  { kind: 'cancel', slug: 'cancel', wireKind: 'cancel', role: 'INSPECTOR', body: { cancel_reason: '重复上报' },
    status: 200, result: { ...detail, status: 'CANCELLED' },
    send: (store: Store) => store.cancel(ticketId, '重复上报') },
] as const

function storageKey(owner = ownerId) {
  return `tomori:ticket-operations:v1:${owner}`
}

function storageValue(owner = ownerId) {
  return sessionStorage.getItem(storageKey(owner))
}

function authenticatedAccount(id: number, role: RoleCode): AccountOut {
  return {
    id, username: `fixture-${id}`, full_name: `测试账号 ${id}`, employee_no: null,
    phone: null, email: null, status: 'ACTIVE', role_code: role, skills: [],
    max_active_dispatch: 5, token_version: 1, manager_account_id: null,
    last_login_at: null, created_at: timestamp,
  }
}

function authenticate(id = ownerId, role: RoleCode = 'ADMIN') {
  const auth = useAuthStore(pinia)
  auth.token = 'opaque-test-token'
  auth.roleCode = role
  auth.account = authenticatedAccount(id, role)
  auth.meLoaded = true
  return auth
}

function rebuildStore(): Store {
  useTicketsStore(pinia).$dispose()
  delete pinia.state.value.tickets
  return useTicketsStore(pinia)
}

function response(config: Request, data: unknown, status = 200): AxiosResponse<unknown> {
  return { config, data, status, statusText: String(status), headers: new AxiosHeaders() }
}

function oldEpochConflict(config: Request, matchingRequestId: boolean) {
  const code = 'OPERATION_OLD_EPOCH'
  const requestId = 'task233-wire-request'
  const res = response(config, { error: {
    code, message: '操作结果须核对', message_key: `error.${code.toLowerCase()}`,
    details: { operation_status: 'OLD_EPOCH_RESULT_UNKNOWN' }, request_id: requestId, timestamp,
  } }, 409)
  res.headers = new AxiosHeaders({ 'x-request-id': matchingRequestId ? requestId : 'wrong-request' })
  return new AxiosError('Conflict', AxiosError.ERR_BAD_REQUEST, config, undefined, res)
}

function lost(config: Request) {
  return new AxiosError('Response lost', AxiosError.ERR_NETWORK, config)
}

function route(config: Request) {
  return `${config.method} ${config.url}`
}

function jsonBody(config: Request): unknown {
  return JSON.parse(String(config.data))
}

function operationUrl(operation: Descriptor) {
  return `${detailUrl}/operations/${operation.operationId}`
}

function expectQuery(config: Request, operation: Descriptor, kind: string) {
  expect(route(config)).toBe(`get ${operationUrl(operation)}`)
  expect(config.params).toEqual({ version: 1, epoch, kind, base_generation: generation })
  expect(config.data).toBeUndefined()
  expect(config.headers.has('Idempotency-Key')).toBe(false)
}

function deferRequest() {
  let arrive!: (config: Request) => void
  let respond!: (value: AxiosResponse<unknown>) => void
  const arrived = new Promise<Request>(resolve => { arrive = resolve })
  const result = new Promise<AxiosResponse<unknown>>(resolve => { respond = resolve })
  return { arrive, arrived, respond, result }
}

beforeEach(() => {
  sessionStorage.clear()
  useAuthStore(pinia).clearSession()
  useErrorBannerStore(pinia).clear()
  rebuildStore()
  vi.stubGlobal('crypto', webcrypto)
  apiClient.defaults.adapter = async config => { throw new Error(`Unexpected request ${route(config)}`) }
})

afterEach(() => {
  apiClient.defaults.adapter = originalAdapter
  useAuthStore(pinia).clearSession()
  useErrorBannerStore(pinia).clear()
  sessionStorage.clear()
  vi.unstubAllGlobals()
})

describe('task233 ticket operation wire protocol', () => {
  it.each([
    ...writes.map(write => ({ name: write.kind, write, fallback: false })),
    { name: 'dispatch without crypto.subtle or crypto.randomUUID', write: writes[0], fallback: true },
  ])('persists the exact $name descriptor before posting to its original endpoint', async ({ write, fallback }) => {
    if (fallback) vi.stubGlobal('crypto', { getRandomValues: (bytes: Uint8Array) => bytes.fill(0xff) })
    authenticate(ownerId, write.role)
    const store = useTicketsStore(pinia)
    const calls: string[] = []
    const writeUrl = `${detailUrl}/${write.slug}`
    apiClient.defaults.adapter = async config => {
      calls.push(route(config))
      if (route(config) === `get ${fenceUrl}`) {
        expect(storageValue()).toBeNull()
        return response(config, { version: 1, epoch, generation })
      }
      if (route(config) === `get ${detailUrl}`) return response(config, detail)
      expect(route(config)).toBe(`post ${writeUrl}`)
      const operationId = config.headers.get('X-Operation-Id')
      expect(operationId).toMatch(/^[a-f\d]{8}-[a-f\d]{4}-4[a-f\d]{3}-[89ab][a-f\d]{3}-[a-f\d]{12}$/)
      if (fallback) expect(operationId).toBe('ffffffff-ffff-4fff-bfff-ffffffffffff')
      const key = createHash('sha256')
        .update(`tomori-ticket-operation-v1:${epoch}:${ownerId}:${ticketId}:${write.wireKind}:${operationId}:${generation}`)
        .digest('hex')
      expect(JSON.parse(storageValue() ?? 'null')).toEqual([{
        version: 1, epoch, owner: String(ownerId), ticket: String(ticketId), kind: write.kind,
        operationId, baseGeneration: generation, key,
      }])
      expect(config.headers.get('Idempotency-Key')).toBe(key)
      expect(config.headers.get('X-Operation-Version')).toBe('1')
      expect(config.headers.get('X-Operation-Epoch')).toBe(epoch)
      expect(config.headers.get('X-Operation-Generation')).toBe(generation)
      expect(config.headers.get('Authorization')).toBe('Bearer opaque-test-token')
      expect(config.headers.get('Content-Type')).toContain('application/json')
      expect(jsonBody(config)).toEqual(write.body)
      return response(config, write.result, write.status)
    }

    await write.send(store)

    expect(calls).toEqual([`get ${fenceUrl}`, `post ${writeUrl}`, `get ${detailUrl}`])
    expect(storageValue()).toBeNull()
    expect(store.recoverableOperations[ticketId]).toBeUndefined()
    expect(store.ticketIntents[ticketId]).toBeUndefined()
  })

  it('blocks persistence and the business POST after a 202 fence response', async () => {
    authenticate()
    const store = useTicketsStore(pinia)
    const calls: string[] = []
    apiClient.defaults.adapter = async config => {
      calls.push(route(config))
      expect(route(config)).toBe(`get ${fenceUrl}`)
      return response(config, { version: 1, epoch, generation }, 202)
    }
    await expect(store.dispatch(ticketId, dispatchPayload)).rejects.toThrow('工单操作水位无效')
    expect(calls).toEqual([`get ${fenceUrl}`])
    expect(storageValue()).toBeNull()
    expect(store.ticketIntents[ticketId]).toBeUndefined()
    expect(store.recoverableOperations[ticketId]).toBeUndefined()
  })

  it('blocks business writes when sessionStorage cannot persist the descriptor', async () => {
    authenticate()
    const store = useTicketsStore(pinia)
    const calls: string[] = []
    apiClient.defaults.adapter = async config => {
      calls.push(route(config))
      expect(route(config)).toBe(`get ${fenceUrl}`)
      return response(config, { version: 1, epoch, generation })
    }
    const writeFailure = new DOMException('Fixture storage quota exceeded', 'QuotaExceededError')
    const setItem = vi.spyOn(Storage.prototype, 'setItem').mockImplementationOnce(() => { throw writeFailure })
    try {
      await expect(store.dispatch(ticketId, dispatchPayload)).rejects.toBe(writeFailure)
      expect(setItem).toHaveBeenCalledExactlyOnceWith(storageKey(), expect.any(String))
    } finally {
      setItem.mockRestore()
    }

    expect(store.operationStorageError).toBe(true)
    expect(storageValue()).toBeNull()
    expect(store.ticketIntents[ticketId]).toBeUndefined()
    expect(store.recoverableOperations[ticketId]).toBeUndefined()
    await expect(store.reassign(ticketId, reassignPayload)).rejects.toThrow('无法读取待核对工单操作')
    expect(calls).toEqual([`get ${fenceUrl}`])
  })

  it('withholds recovery until meLoaded and ignores a late result after auth.account.id changes', async () => {
    const auth = authenticate()
    const store = useTicketsStore(pinia)
    const calls: string[] = []
    const pendingQuery = deferRequest()
    apiClient.defaults.adapter = async config => {
      const request = route(config)
      calls.push(request)
      if (request === `get ${fenceUrl}`) return response(config, { version: 1, epoch, generation })
      if (request === `post ${detailUrl}/dispatch` || request === `post ${detailUrl}/reassign`) throw lost(config)
      expectQuery(config, first, 'dispatch')
      pendingQuery.arrive(config)
      return pendingQuery.result
    }
    await expect(store.dispatch(ticketId, dispatchPayload)).rejects.toMatchObject({ httpStatus: 503 })
    const first = store.recoverableOperations[ticketId]
    const firstSaved = storageValue()
    expect(first.owner).toBe(String(ownerId))
    expect(firstSaved).not.toBeNull()

    auth.meLoaded = false
    const refreshed = rebuildStore()
    expect(refreshed.recoverableOperations[ticketId]).toBeUndefined()
    await expect(refreshed.recoverTicketOperation(ticketId)).rejects.toThrow('STALE_SESSION')
    await expect(refreshed.dispatch(ticketId, dispatchPayload)).rejects.toThrow('请重新核对当前登录账号后再提交')
    expect(calls).toEqual([`get ${fenceUrl}`, `post ${detailUrl}/dispatch`])
    auth.meLoaded = true
    expect(refreshed.recoverableOperations[ticketId]).toEqual(first)
    expect(refreshed.ticketIntents[ticketId]).toBeUndefined()
    expect(() => refreshed.retryTicketIntent(ticketId)).toThrow('TICKET_INTENT_NOT_RETRYABLE')

    const query = refreshed.recoverTicketOperation(ticketId)
    const queryRejected = expect(query).rejects.toThrow('STALE_SESSION')
    const queryConfig = await pendingQuery.arrived
    auth.account = authenticatedAccount(otherOwnerId, 'ADMIN')
    expect(refreshed.recoverableOperations[ticketId]).toBeUndefined()
    await expect(refreshed.reassign(ticketId, reassignPayload)).rejects.toMatchObject({ httpStatus: 503 })
    const second = refreshed.recoverableOperations[ticketId]
    const secondSaved = storageValue(otherOwnerId)
    expect(second).toMatchObject({ owner: String(otherOwnerId), kind: 'reassign' })
    expect(secondSaved).not.toBeNull()

    pendingQuery.respond(response(queryConfig, { status: 'COMMITTED', response_status: 201, response_body: null }))
    await queryRejected
    expect(refreshed.recoverableOperations[ticketId]).toEqual(second)
    expect(refreshed.ticketIntents[ticketId]).toMatchObject({ kind: 'reassign', phase: 'unknown' })
    expect(refreshed.operationNotices[ticketId]).toBeUndefined()
    expect(storageValue()).toBe(firstSaved)
    expect(storageValue(otherOwnerId)).toBe(secondSaved)
    auth.account = authenticatedAccount(ownerId, 'ADMIN')
    expect(refreshed.recoverableOperations[ticketId]).toEqual(first)
    expect(refreshed.ticketIntents[ticketId]).toBeUndefined()
    expect(calls).toEqual([
      `get ${fenceUrl}`, `post ${detailUrl}/dispatch`, `get ${operationUrl(first)}`,
      `get ${fenceUrl}`, `post ${detailUrl}/reassign`,
    ])
  })

  it('ignores a late fence response after logout before persisting or posting', async () => {
    const auth = authenticate()
    const store = useTicketsStore(pinia)
    const pendingFence = deferRequest()
    const calls: string[] = []
    apiClient.defaults.adapter = async config => {
      calls.push(route(config))
      expect(route(config)).toBe(`get ${fenceUrl}`)
      pendingFence.arrive(config)
      return pendingFence.result
    }
    const send = store.dispatch(ticketId, dispatchPayload)
    const rejected = expect(send).rejects.toThrow('STALE_SESSION')
    const config = await pendingFence.arrived
    auth.clearSession()
    authenticate(otherOwnerId)
    pendingFence.respond(response(config, { version: 1, epoch, generation }))
    await rejected
    expect(calls).toEqual([`get ${fenceUrl}`])
    expect(storageValue()).toBeNull()
    expect(storageValue(otherOwnerId)).toBeNull()
    expect(store.ticketIntents[ticketId]).toBeUndefined()
    expect(store.recoverableOperations[ticketId]).toBeUndefined()
  })

  it('recognizes a trusted old-epoch 409 after refresh and never re-sends the business POST', async () => {
    authenticate()
    const calls: string[] = []
    const store = useTicketsStore(pinia)
    let matchingRequestId = false
    apiClient.defaults.adapter = async config => {
      const request = route(config)
      calls.push(request)
      if (request === `get ${fenceUrl}`) return response(config, { version: 1, epoch, generation })
      if (request === `post ${detailUrl}/dispatch`) throw lost(config)
      if (request === `get ${detailUrl}`) return response(config, detail)
      expectQuery(config, operation, 'dispatch')
      throw oldEpochConflict(config, matchingRequestId)
    }
    await expect(store.dispatch(ticketId, dispatchPayload)).rejects.toMatchObject({ httpStatus: 503 })
    const operation = store.recoverableOperations[ticketId]
    const persisted = storageValue()
    const refreshed = rebuildStore()
    expect(refreshed.recoverableOperations[ticketId]).toEqual(operation)
    await expect(refreshed.dispatch(ticketId, dispatchPayload)).rejects.toThrow('TICKET_INTENT_PENDING')
    expect(() => refreshed.retryTicketIntent(ticketId)).toThrow('TICKET_INTENT_NOT_RETRYABLE')
    await expect(refreshed.recoverTicketOperation(ticketId)).rejects.toMatchObject({
      httpStatus: 409, error: { code: 'OPERATION_OLD_EPOCH' },
    })
    expect(refreshed.recoverableOperations[ticketId]).toEqual(operation)
    expect(refreshed.operationNotices[ticketId]).toBeUndefined()
    expect(storageValue()).toBe(persisted)

    matchingRequestId = true
    await expect(refreshed.recoverTicketOperation(ticketId)).resolves.toBe('OLD_EPOCH_RESULT_UNKNOWN')
    expect(refreshed.operationNotices[ticketId]).toBe('OLD_EPOCH_RESULT_UNKNOWN')
    expect(refreshed.recoverableOperations[ticketId]).toBeUndefined()
    expect(storageValue()).toBeNull()
    expect(calls).toEqual([
      `get ${fenceUrl}`, `post ${detailUrl}/dispatch`, `get ${operationUrl(operation)}`,
      `get ${operationUrl(operation)}`, `get ${detailUrl}`,
    ])
  })

  it('abandons one tab safely and reconciles the other tab from the same generation without re-sending either POST', async () => {
    authenticate()
    const calls: string[] = []
    const firstStore = useTicketsStore(pinia)
    let serverGeneration: string = generation
    let abandonHttpStatus = 202
    apiClient.defaults.adapter = async config => {
      const request = route(config)
      calls.push(request)
      if (request === `get ${fenceUrl}`) return response(config, { version: 1, epoch, generation: serverGeneration })
      if (request === `post ${detailUrl}/dispatch` || request === `post ${detailUrl}/reassign`) {
        expect(config.headers.get('X-Operation-Generation')).toBe(generation)
        throw lost(config)
      }
      if (request === `get ${detailUrl}`) return response(config, detail)
      if (request === `post ${operationUrl(first)}/abandon`) {
        expect(jsonBody(config)).toEqual({ version: 1, epoch, kind: 'dispatch', base_generation: generation })
        expect(config.headers.has('Idempotency-Key')).toBe(false)
        expect(serverGeneration).toBe(generation)
        if (abandonHttpStatus === 200) serverGeneration = nextGeneration
        return response(config, { status: 'ABANDONED_SAFE' }, abandonHttpStatus)
      }
      expectQuery(config, second, 'reassign')
      return response(config, { status: serverGeneration === generation ? 'UNKNOWN' : 'FENCED_RESULT_UNKNOWN' })
    }

    await expect(firstStore.dispatch(ticketId, dispatchPayload)).rejects.toMatchObject({ httpStatus: 503 })
    const first = firstStore.recoverableOperations[ticketId]
    const firstSaved = storageValue()!
    sessionStorage.removeItem(storageKey())
    const secondStore = rebuildStore()
    await expect(secondStore.reassign(ticketId, reassignPayload)).rejects.toMatchObject({ httpStatus: 503 })
    const second = secondStore.recoverableOperations[ticketId]
    const secondSaved = storageValue()!
    expect(second.operationId).not.toBe(first.operationId)
    expect(second.key).not.toBe(first.key)
    expect(second).toMatchObject({ epoch: first.epoch, owner: first.owner, ticket: first.ticket, baseGeneration: first.baseGeneration })
    await expect(secondStore.recoverTicketOperation(ticketId)).resolves.toBe('UNKNOWN')
    expect(storageValue()).toBe(secondSaved)

    sessionStorage.setItem(storageKey(), firstSaved)
    const firstRefreshed = rebuildStore()
    await expect(firstRefreshed.recoverTicketOperation(ticketId, true)).rejects.toThrow('工单操作结果无效')
    expect(firstRefreshed.recoverableOperations[ticketId]).toEqual(first)
    expect(firstRefreshed.operationNotices[ticketId]).toBeUndefined()
    expect(storageValue()).toBe(firstSaved)
    await expect(firstRefreshed.reassign(ticketId, reassignPayload)).rejects.toThrow('TICKET_INTENT_PENDING')

    abandonHttpStatus = 200
    await expect(firstRefreshed.recoverTicketOperation(ticketId, true)).resolves.toBe('ABANDONED_SAFE')
    expect(firstRefreshed.operationNotices[ticketId]).toBe('ABANDONED_SAFE')
    expect(firstRefreshed.recoverableOperations[ticketId]).toBeUndefined()
    expect(storageValue()).toBeNull()

    sessionStorage.setItem(storageKey(), secondSaved)
    const secondRefreshed = rebuildStore()
    expect(secondRefreshed.recoverableOperations[ticketId]).toEqual(second)
    expect(() => secondRefreshed.retryTicketIntent(ticketId)).toThrow('TICKET_INTENT_NOT_RETRYABLE')
    await expect(secondRefreshed.recoverTicketOperation(ticketId)).resolves.toBe('FENCED_RESULT_UNKNOWN')
    expect(secondRefreshed.operationNotices[ticketId]).toBe('FENCED_RESULT_UNKNOWN')
    expect(secondRefreshed.recoverableOperations[ticketId]).toBeUndefined()
    expect(storageValue()).toBeNull()
    expect(calls).toEqual([
      `get ${fenceUrl}`, `post ${detailUrl}/dispatch`, `get ${fenceUrl}`, `post ${detailUrl}/reassign`,
      `get ${operationUrl(second)}`, `post ${operationUrl(first)}/abandon`,
      `post ${operationUrl(first)}/abandon`, `get ${detailUrl}`, `get ${operationUrl(second)}`, `get ${detailUrl}`,
    ])
  })

  it.each([
    { failure: 'wrong 2xx', status: 200, body: { id: 101, ticket_id: ticketId, ticket_status: 'DISPATCHED' } },
    { failure: 'empty body', status: 201, body: null },
    { failure: '204 No Content', status: 204, body: null },
  ])('keeps a $failure write unknown until a valid query receipt', async ({ status, body }) => {
    authenticate()
    const store = useTicketsStore(pinia)
    const calls: string[] = []
    const committed = { status: 'COMMITTED', response_status: 201, response_body: null }
    const queryReplies = [
      { status: 202, body: { status: 'ABANDONED_SAFE' } },
      { status: 202, body: committed },
      { status: 200, body: committed },
    ]
    apiClient.defaults.adapter = async config => {
      const request = route(config)
      calls.push(request)
      if (request === `get ${fenceUrl}`) return response(config, { version: 1, epoch, generation })
      if (request === `post ${detailUrl}/dispatch`) return response(config, body, status)
      if (request === `get ${detailUrl}`) return response(config, detail)
      expectQuery(config, operation, 'dispatch')
      const reply = queryReplies.shift()!
      return response(config, reply.body, reply.status)
    }

    await expect(store.dispatch(ticketId, dispatchPayload)).rejects.toThrow('工单操作响应无效')
    const operation = store.recoverableOperations[ticketId]
    const persisted = storageValue()
    expect(persisted).not.toBeNull()
    expect(store.ticketIntents[ticketId]).toMatchObject({ phase: 'unknown' })
    for (let attempt = 0; attempt < 2; attempt++) {
      await expect(store.recoverTicketOperation(ticketId)).rejects.toThrow('工单操作结果无效')
      expect(store.recoverableOperations[ticketId]).toEqual(operation)
      expect(store.operationNotices[ticketId]).toBeUndefined()
      expect(storageValue()).toBe(persisted)
      await expect(store.reassign(ticketId, reassignPayload)).rejects.toThrow('TICKET_INTENT_PENDING')
    }

    await expect(store.recoverTicketOperation(ticketId)).resolves.toBe('COMMITTED')
    expect(store.operationNotices[ticketId]).toBe('COMMITTED')
    expect(store.recoverableOperations[ticketId]).toBeUndefined()
    expect(storageValue()).toBeNull()
    expect(calls).toEqual([
      `get ${fenceUrl}`, `post ${detailUrl}/dispatch`, `get ${operationUrl(operation)}`,
      `get ${operationUrl(operation)}`, `get ${operationUrl(operation)}`, `get ${detailUrl}`,
    ])
  })
})
