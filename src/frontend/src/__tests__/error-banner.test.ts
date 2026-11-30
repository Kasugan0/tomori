import { beforeEach, describe, expect, it } from 'vitest'
import { createPinia, setActivePinia } from 'pinia'
import { useErrorBannerStore } from '@/stores/errorBanner'
import type { ApiError } from '@/shared/types'

function apiError(code: string, status: number, details: ApiError['error']['details'] = null): ApiError {
  return { httpStatus: status, error: { code, message: '', details, request_id: 'req-42' } }
}

describe('API error banner', () => {
  it('preserves server messages and substitutes a missing request ID', () => {
    const store = useErrorBannerStore()
    const error = apiError('UNKNOWN_ERROR', 503)
    error.error.message = '服务暂不可用'
    error.error.request_id = ''
    store.showFromApiError(error)
    expect(store.banner).toMatchObject({ message: '服务暂不可用（请求编号：-）', requestId: '-', variant: 'error' })
  })

  it('displays custom failures with an optional request ID', () => {
    const store = useErrorBannerStore()
    store.showCustom({ httpStatus: 422, code: 'INVALID', message: '输入无效', variant: 'warning', conflict: null })
    expect(store.banner).toMatchObject({ message: '输入无效', requestId: '-', variant: 'warning' })
    store.showCustom({ httpStatus: 409, code: 'CONFLICT', message: '状态已改变', variant: 'warning', conflict: null, requestId: 'req-9' })
    expect(store.banner?.requestId).toBe('req-9')
  })

  it('explains why a technician cannot be dispatched and maps vision fallback messages', () => {
    const store = useErrorBannerStore()
    store.showFromApiError(apiError('DISPATCH_TECHNICIAN_NOT_ELIGIBLE', 409, { reason: 'NO_REGION_SCOPE' }))
    expect(store.banner?.message).toContain('该维修人员未获此运维区域的维修授权')
    const vision = apiError('VISION_TIMEOUT', 503)
    vision.error.message_key = 'vision.timeout.manual_fallback'
    store.showFromApiError(vision)
    expect(store.banner?.message).toBe('图像识别超时，请直接填写人工报障单或稍后重试识别。')
    expect(store.banner?.variant).toBe('info')
  })

  beforeEach(() => setActivePinia(createPinia()))

  it('shows the existing ticket link for a duplicate', () => {
    const store = useErrorBannerStore()
    store.showFromApiError(apiError('DUPLICATE_ACTIVE_TICKET', 409, {
      existing_ticket_id: 42, existing_ticket_no: 'T-42', existing_status: 'IN_REPAIR',
    }))
    expect(store.banner?.variant).toBe('warning')
    expect(store.banner?.conflict).toEqual({ existingTicketId: 42, existingTicketNo: 'T-42', existingStatus: 'IN_REPAIR' })
    store.clear()
    expect(store.banner).toBeNull()
  })

  it('only creates a conflict link with an ID and ticket number', () => {
    const store = useErrorBannerStore()
    store.showFromApiError(apiError('DUPLICATE_ACTIVE_TICKET', 409, { existing_ticket_id: 42 }))
    expect(store.banner?.conflict).toBeNull()
    store.showFromApiError(apiError('DUPLICATE_ACTIVE_TICKET', 409, { existing_ticket_id: 42, existing_ticket_no: 'T-42' }))
    expect(store.banner?.conflict).toEqual({ existingTicketId: 42, existingTicketNo: 'T-42', existingStatus: '' })
  })

  it('includes missing electrical safety checks and the request id for server errors', () => {
    const store = useErrorBannerStore()
    store.showFromApiError(apiError('ELECTRICAL_SAFETY_CHECK_REQUIRED', 422, { missing_items: ['power_isolated'] }))
    expect(store.banner?.message).toContain('power_isolated')
    store.showFromApiError(apiError('UNKNOWN_ERROR', 500))
    expect(store.banner?.message).toContain('req-42')
    expect(store.banner?.variant).toBe('error')
  })

  it('treats vision fallback as informational while preserving the error code', () => {
    const store = useErrorBannerStore()
    store.showFromApiError(apiError('VISION_TIMEOUT', 503))
    expect(store.banner?.variant).toBe('info')
    expect(store.banner?.code).toBe('VISION_TIMEOUT')
    expect(store.banner?.message).not.toContain('req-42')
  })
})
