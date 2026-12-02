import { computed, ref, watch } from 'vue'
import { defineStore } from 'pinia'
import { apiClient } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'

export interface UploadLimits {
  max_file_bytes: number
  max_files: number
  ai_request_timeout_ms: number
}

export class UploadLimitsError extends Error {
  constructor(readonly code: string, message: string) {
    super(message)
    this.name = 'UploadLimitsError'
  }
}

function invalidLimits(): UploadLimitsError {
  return new UploadLimitsError('INVALID_UPLOAD_LIMITS', '服务端上传限制无效，暂时无法上传，请重试')
}

function isLimit(value: unknown, maximum: number): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0 && value <= maximum
}

export function parseUploadLimits(data: unknown): UploadLimits {
  if (typeof data !== 'object' || data === null || !('upload_limits' in data)) {
    throw invalidLimits()
  }
  const limits = data.upload_limits
  if (typeof limits !== 'object' || limits === null) throw invalidLimits()
  const { max_file_bytes, max_files, ai_request_timeout_ms } = limits as Record<string, unknown>
  // The AI limit bounds client waiting only; it does not impose a backend execution deadline.
  if (!isLimit(max_file_bytes, 15 * 1024 * 1024) || !isLimit(max_files, 10)
    || !isLimit(ai_request_timeout_ms, 30 * 60 * 1000)) throw invalidLimits()
  return { max_file_bytes, max_files, ai_request_timeout_ms }
}

export const useUploadLimitsStore = defineStore('uploadLimits', () => {
  const auth = useAuthStore(pinia)
  const limits = ref<UploadLimits | null>(null)
  const status = ref<'idle' | 'loading' | 'ready' | 'error'>('idle')
  const error = ref<UploadLimitsError | null>(null)
  const errorMessage = computed(() => error.value?.message ?? '')
  const canUpload = computed(() => status.value === 'ready' && limits.value !== null)
  let pending: Promise<UploadLimits> | null = null
  let revision = 0

  watch(() => auth.sessionGeneration, () => {
    revision += 1
    limits.value = null
    status.value = 'idle'
    error.value = null
    pending = null
  }, { flush: 'sync' })

  function load(): Promise<UploadLimits> {
    if (pending) return pending
    const current = revision
    status.value = 'loading'
    limits.value = null
    error.value = null
    const request = apiClient.get<unknown>('/health', {
      metaFlags: { skipGlobalErrorBanner: true, skipAuthRedirect: true },
    }).then(({ data }) => {
      if (current !== revision) throw new Error('STALE_SESSION')
      const result = parseUploadLimits(data)
      limits.value = result
      status.value = 'ready'
      return result
    }).catch((reason: unknown) => {
      if (current !== revision) throw reason
      const failure = reason instanceof UploadLimitsError
        ? reason
        : new UploadLimitsError('UPLOAD_LIMITS_UNAVAILABLE', '无法加载上传限制，暂时无法上传，请重试')
      status.value = 'error'
      error.value = failure
      throw failure
    }).finally(() => {
      if (current === revision) pending = null
    })
    pending = request
    return request
  }

  function ensure(): Promise<UploadLimits> {
    if (status.value === 'ready' && limits.value) return Promise.resolve(limits.value)
    if (status.value === 'error') return Promise.reject(error.value)
    return load()
  }

  return { limits, status, error, errorMessage, canUpload, load, ensure }
})

export async function requireUploadLimits(files: readonly File[]): Promise<UploadLimits> {
  const limits = await useUploadLimitsStore(pinia).ensure()
  if (files.length > limits.max_files) {
    throw new UploadLimitsError('TOO_MANY_FILES', `最多可上传 ${limits.max_files} 张图片`)
  }
  if (files.some((file) => file.size > limits.max_file_bytes)) {
    throw new UploadLimitsError('IMAGE_SIZE_EXCEEDED', `单张图片不得超过 ${limits.max_file_bytes} 字节`)
  }
  return limits
}
