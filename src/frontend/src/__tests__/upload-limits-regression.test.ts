// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AxiosError, AxiosHeaders, type AxiosAdapter, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios'
import { analyzeAiCandidatesApi, createManualTicketMultipartApi, uploadTicketEvidencesApi } from '@/api/tickets'
import { apiClient } from '@/shared/api'
import { parseUploadLimits, useUploadLimitsStore } from '@/shared/uploadLimits'
import { useAuthStore } from '@/stores/auth'
import { pinia } from '@/stores/pinia'

const limits = { max_file_bytes: 15 * 1024 * 1024, max_files: 10, ai_request_timeout_ms: 690000 }
type Pending = {
  config: InternalAxiosRequestConfig
  resolve: (response: AxiosResponse) => void
  reject: (error: AxiosError) => void
}
const pending: Pending[] = []
const originalAdapter = apiClient.defaults.adapter
const adapter: AxiosAdapter = (config) => new Promise((resolve, reject) => {
  pending.push({ config, resolve, reject })
})

async function nextRequest(url: string): Promise<Pending> {
  await vi.waitFor(() => expect(pending.length).toBeGreaterThan(0))
  const request = pending.shift()!
  expect(request.config.url).toBe(url)
  return request
}

function reply(request: Pending, data: unknown): void {
  request.resolve({ data, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config: request.config })
}

beforeEach(() => {
  pending.length = 0
  useAuthStore(pinia).clearSession()
  apiClient.defaults.adapter = adapter
})

afterEach(() => {
  apiClient.defaults.adapter = originalAdapter
})

describe('health upload limits', () => {
  it('accepts the published limits and rejects invalid values and values above each ceiling', () => {
    expect(parseUploadLimits({ upload_limits: limits })).toEqual(limits)
    expect(parseUploadLimits({ upload_limits: { max_file_bytes: 1, max_files: 1, ai_request_timeout_ms: 1800000 } }).ai_request_timeout_ms).toBe(1800000)
    for (const invalid of [
      null, {}, { upload_limits: null },
      { upload_limits: { ...limits, max_file_bytes: 15 * 1024 * 1024 + 1 } },
      { upload_limits: { ...limits, max_files: 11 } },
      { upload_limits: { ...limits, ai_request_timeout_ms: 1800001 } },
      { upload_limits: { ...limits, max_files: 0 } },
      { upload_limits: { ...limits, max_files: 1.5 } },
      { upload_limits: { ...limits, max_file_bytes: '10' } },
      { upload_limits: { ...limits, ai_request_timeout_ms: NaN } },
      { upload_limits: { max_file_bytes: 1, max_files: 1 } },
    ]) expect(() => parseUploadLimits(invalid)).toThrow('服务端上传限制无效')
  })

  it('blocks after failure and permits an explicit retry', async () => {
    const store = useUploadLimitsStore(pinia)
    const first = store.load()
    const failed = expect(first).rejects.toMatchObject({ code: 'UPLOAD_LIMITS_UNAVAILABLE' })
    const request = await nextRequest('/health')
    request.reject(new AxiosError('network', 'ERR_NETWORK', request.config))
    await failed
    expect(store.status).toBe('error')
    expect(store.canUpload).toBe(false)
    expect(store.errorMessage).toContain('请重试')
    await expect(store.ensure()).rejects.toMatchObject({ code: 'UPLOAD_LIMITS_UNAVAILABLE' })
    expect(pending).toHaveLength(0)
    const retry = store.load()
    reply(await nextRequest('/health'), { upload_limits: limits })
    await expect(retry).resolves.toEqual(limits)
    expect(store.canUpload).toBe(true)
    expect(store.errorMessage).toBe('')
  })

  it('discards an old session response without disturbing the new session', async () => {
    const store = useUploadLimitsStore(pinia)
    const old = store.load()
    const rejected = expect(old).rejects.toBeDefined()
    const oldRequest = await nextRequest('/health')
    useAuthStore(pinia).clearSession()
    expect(store.status).toBe('idle')
    const current = store.load()
    const currentRequest = await nextRequest('/health')
    reply(oldRequest, { upload_limits: limits })
    await rejected
    expect(store.status).toBe('loading')
    const nextLimits = { ...limits, max_files: 2 }
    reply(currentRequest, { upload_limits: nextLimits })
    await expect(current).resolves.toEqual(nextLimits)
    expect(store.limits).toEqual(nextLimits)
  })

  it('uses the announced AI timeout and blocks oversized files or counts before POST', async () => {
    const smallLimits = { max_file_bytes: 3, max_files: 1, ai_request_timeout_ms: 123456 }
    const file = new File(['abc'], 'ok.jpg', { type: 'image/jpeg' })
    const operation = analyzeAiCandidatesApi({ files: [file] }, 'test-key-123')
    reply(await nextRequest('/health'), { upload_limits: smallLimits })
    const post = await nextRequest('/tickets/ai-candidates')
    expect(post.config.timeout).toBe(123456)
    expect(post.config.headers.get('Idempotency-Key')).toBe('test-key-123')
    reply(post, { candidates: [] })
    await operation
    await expect(analyzeAiCandidatesApi({ files: [file, file] }, 'test-key-123'))
      .rejects.toMatchObject({ code: 'TOO_MANY_FILES' })
    await expect(analyzeAiCandidatesApi({ files: [new File(['abcd'], 'large.jpg')] }, 'test-key-123'))
      .rejects.toMatchObject({ code: 'IMAGE_SIZE_EXCEEDED' })
    expect(pending).toHaveLength(0)
  })

  it.each(['AI', 'manual', 'evidence'] as const)('rejects %s upload if the session changes while ready limits resolve', async (kind) => {
    const store = useUploadLimitsStore(pinia)
    const load = store.load()
    reply(await nextRequest('/health'), { upload_limits: limits })
    await load
    expect(store.canUpload).toBe(true)
    const file = new File(['a'], 'a.jpg')
    const upload = kind === 'AI'
      ? analyzeAiCandidatesApi({ files: [file] }, 'test-key-123')
      : kind === 'manual'
        ? createManualTicketMultipartApi({ files: [file], lighting_point_id: 1, fault_type: 'OTHER', title: 'test' }, 'test-key-123')
        : uploadTicketEvidencesApi(1, [file], 'INSPECTION_PHOTO')
    const rejected = expect(upload).rejects.toThrow('STALE_SESSION')
    const auth = useAuthStore(pinia)
    auth.clearSession()
    auth.token = 'new-session-token'
    await rejected
    expect(pending).toHaveLength(0)
  })

  it('does not send an AI request when health fields are invalid', async () => {
    const operation = analyzeAiCandidatesApi({ files: [new File(['a'], 'a.jpg')] }, 'test-key-123')
    const rejected = expect(operation).rejects.toMatchObject({ code: 'INVALID_UPLOAD_LIMITS' })
    reply(await nextRequest('/health'), { upload_limits: { ...limits, max_files: 11 } })
    await rejected
    expect(useUploadLimitsStore(pinia).canUpload).toBe(false)
    expect(pending).toHaveLength(0)
  })
})
