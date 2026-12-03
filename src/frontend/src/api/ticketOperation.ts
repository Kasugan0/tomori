import { apiClient } from '@/shared/api'
import { generateUuidV4 } from '@/shared/idempotency'
import { sha256 } from '@/shared/sha256'

export const operationKinds = {
  confirm: 'confirm',
  cancel: 'cancel',
  regrade: 'regrade',
  dispatch: 'dispatch',
  reassign: 'reassign',
  acceptance: 'acceptance',
  reviewResolve: 'review_resolve',
} as const

export type TicketOperationKind = keyof typeof operationKinds

export type TicketOperation = {
  version: 1
  epoch: string
  owner: string
  ticket: string
  kind: TicketOperationKind
  operationId: string
  baseGeneration: string
  key: string
}

export type TicketOperationResult =
  | { status: 'COMMITTED'; response_status: number; response_body: unknown }
  | { status: 'UNKNOWN' }
  | { status: 'ABANDONED_SAFE' }
  | { status: 'FENCED_RESULT_UNKNOWN' }

const MAX_GENERATION = '9223372036854775807'
const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const POSITIVE_DECIMAL_PATTERN = /^[1-9][0-9]*$/
const GENERATION_PATTERN = /^(?:0|[1-9][0-9]{0,18})$/
const KEY_PATTERN = /^[0-9a-f]{64}$/
const STORAGE_PREFIX = 'tomori:ticket-operations:v1:'
const metaFlags = { skipGlobalErrorBanner: true }

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isUuid(value: unknown): value is string {
  return typeof value === 'string' && UUID_PATTERN.test(value)
}

function isOperationKind(value: unknown): value is TicketOperationKind {
  return typeof value === 'string' && Object.hasOwn(operationKinds, value)
}

function isBaseGeneration(value: unknown): value is string {
  return typeof value === 'string' && GENERATION_PATTERN.test(value)
    && (value.length < MAX_GENERATION.length || value < MAX_GENERATION)
}

function canonicalId(value: number): string {
  if (!Number.isSafeInteger(value) || value <= 0) throw new Error('工单或账号标识无效')
  return String(value)
}

export async function prepareTicketOperation(
  owner: number,
  ticket: number,
  kind: TicketOperationKind,
  sessionGeneration: number,
): Promise<TicketOperation> {
  const ownerId = canonicalId(owner)
  const ticketId = canonicalId(ticket)
  if (!isOperationKind(kind)) throw new Error('工单操作类型无效')

  const { data, status } = await apiClient.get<unknown>(`/tickets/${ticketId}/operation-fence`, {
    sessionGeneration,
    metaFlags,
  })
  if (status !== 200 || !isRecord(data) || data.version !== 1 || !isUuid(data.epoch)) {
    throw new Error('工单操作水位无效')
  }
  if (data.generation === MAX_GENERATION) throw new Error('工单操作代数已达上限')
  if (!isBaseGeneration(data.generation)) throw new Error('工单操作水位无效')

  const { epoch, generation: baseGeneration } = data
  const operationId = generateUuidV4()
  const value = `tomori-ticket-operation-v1:${epoch}:${ownerId}:${ticketId}:${operationKinds[kind]}:${operationId}:${baseGeneration}`
  const bytes = new TextEncoder().encode(value)
  const subtle = globalThis.crypto?.subtle
  const digest = subtle ? new Uint8Array(await subtle.digest('SHA-256', bytes)) : sha256(bytes)
  const key = Array.from(digest, (byte) => byte.toString(16).padStart(2, '0')).join('')
  return { version: 1, epoch, owner: ownerId, ticket: ticketId, kind, operationId, baseGeneration, key }
}

export function operationHeaders(op: TicketOperation): Record<string, string> {
  return {
    'Idempotency-Key': op.key,
    'X-Operation-Version': String(op.version),
    'X-Operation-Epoch': op.epoch,
    'X-Operation-Id': op.operationId,
    'X-Operation-Generation': op.baseGeneration,
  }
}

function operationIdentity(op: TicketOperation) {
  return {
    version: op.version,
    epoch: op.epoch,
    kind: operationKinds[op.kind],
    base_generation: op.baseGeneration,
  }
}

function parseOperationResult(
  data: unknown,
  kind: TicketOperationKind,
  pendingStatus: 'UNKNOWN' | 'ABANDONED_SAFE',
): TicketOperationResult {
  if (isRecord(data)) {
    const { status, response_status, response_body } = data
    const expectedStatus = kind === 'dispatch' ? 201 : 200
    if (status === 'COMMITTED' && response_status === expectedStatus && Object.hasOwn(data, 'response_body')) {
      return { status: 'COMMITTED', response_status: expectedStatus, response_body }
    }
    if (status === pendingStatus) return { status: pendingStatus }
    if (status === 'FENCED_RESULT_UNKNOWN') return { status: 'FENCED_RESULT_UNKNOWN' }
  }
  throw new Error('工单操作结果无效')
}

export async function queryTicketOperation(op: TicketOperation, sessionGeneration: number): Promise<TicketOperationResult> {
  const { data, status } = await apiClient.get<unknown>(`/tickets/${op.ticket}/operations/${op.operationId}`, {
    params: operationIdentity(op),
    sessionGeneration,
    metaFlags,
  })
  if (status !== 200) throw new Error('工单操作结果无效')
  return parseOperationResult(data, op.kind, 'UNKNOWN')
}

export async function abandonTicketOperation(op: TicketOperation, sessionGeneration: number): Promise<TicketOperationResult> {
  const { data, status } = await apiClient.post<unknown>(
    `/tickets/${op.ticket}/operations/${op.operationId}/abandon`,
    operationIdentity(op),
    { sessionGeneration, metaFlags },
  )
  if (status !== 200) throw new Error('工单操作结果无效')
  return parseOperationResult(data, op.kind, 'ABANDONED_SAFE')
}

function isOperation(value: unknown, owner: string): value is TicketOperation {
  return isRecord(value) && Object.keys(value).length === 8
    && value.version === 1 && value.owner === owner
    && typeof value.ticket === 'string' && POSITIVE_DECIMAL_PATTERN.test(value.ticket)
    && Number.isSafeInteger(Number(value.ticket))
    && isUuid(value.epoch) && isOperationKind(value.kind) && isUuid(value.operationId)
    && isBaseGeneration(value.baseGeneration) && typeof value.key === 'string' && KEY_PATTERN.test(value.key)
}

function readOperations(owner: string): TicketOperation[] {
  const raw = sessionStorage.getItem(`${STORAGE_PREFIX}${owner}`)
  if (raw === null) return []

  const operations: unknown = JSON.parse(raw)
  if (!Array.isArray(operations) || !operations.every((op) => isOperation(op, owner))
    || new Set(operations.map((op) => op.ticket)).size !== operations.length) {
    throw new Error('工单操作记录无效')
  }
  return operations
}

export function readTicketOperations(owner: number): TicketOperation[] {
  return readOperations(canonicalId(owner))
}

export function persistTicketOperation(op: TicketOperation): void {
  const { version, epoch, owner, ticket, kind, operationId, baseGeneration, key } = op
  const descriptor = { version, epoch, owner, ticket, kind, operationId, baseGeneration, key }
  if (typeof owner !== 'string' || owner !== canonicalId(Number(owner)) || !isOperation(descriptor, owner)) {
    throw new Error('工单操作记录无效')
  }

  const operations = readOperations(owner)
  const existing = operations.find((operation) => operation.ticket === ticket)
  if (existing) {
    if (existing.operationId === operationId && existing.key === key && existing.epoch === epoch
      && existing.kind === kind && existing.baseGeneration === baseGeneration) return
    throw new Error('此工单有待确认的操作记录')
  }
  sessionStorage.setItem(`${STORAGE_PREFIX}${owner}`, JSON.stringify([...operations, descriptor]))
}

export function removeTicketOperation(op: TicketOperation): void {
  const owner = canonicalId(Number(op.owner))
  if (owner !== op.owner || !isOperation(op, owner)) throw new Error('工单操作记录无效')
  const operations = readOperations(owner)
  const remaining = operations.filter(({ ticket, operationId }) => ticket !== op.ticket || operationId !== op.operationId)
  if (remaining.length === operations.length) return

  const storageKey = `${STORAGE_PREFIX}${owner}`
  if (remaining.length) sessionStorage.setItem(storageKey, JSON.stringify(remaining))
  else sessionStorage.removeItem(storageKey)
}
