import { ref, shallowRef, watch } from 'vue'
import { useAuthStore } from '@/stores/auth'
import { defineStore } from 'pinia'
import {
  acceptDispatchApi,
  completeDispatchApi,
  escalateDispatchApi,
  listDispatchesApi,
  rejectDispatchApi,
  type CompleteRepairPayload,
  type CompleteRepairResponseOut,
  type DispatchListParams,
} from '@/api/dispatches'
import { fetchAllPages } from '@/shared/pagination'
import type { DispatchRecordOut } from '@/shared/types'

export const useDispatchesStore = defineStore('dispatches', () => {
  const myDispatches = ref<DispatchRecordOut[]>([])
  const lastCompletion = shallowRef<{ session: number; dispatch: DispatchRecordOut } | null>(null)
  const total = ref(0)
  const loading = ref(false)

  const auth = useAuthStore()
  let latestFetch = 0
  watch(() => auth.sessionGeneration, () => {
    myDispatches.value = []
    lastCompletion.value = null
    total.value = 0
    loading.value = false
  }, { flush: 'sync' })

  async function fetchMine(params?: DispatchListParams): Promise<void> {
    const session = auth.sessionGeneration
    const request = ++latestFetch
    loading.value = true
    try {
      const result = await fetchAllPages((page, pageSize) => {
        if (session !== auth.sessionGeneration) throw new Error('STALE_SESSION')
        return listDispatchesApi({ ...params, page, page_size: pageSize })
      })
      if (session !== auth.sessionGeneration) throw new Error('STALE_SESSION')
      if (request !== latestFetch) return
      myDispatches.value = result
      total.value = result.length
    } finally {
      if (session === auth.sessionGeneration && request === latestFetch) loading.value = false
    }
  }

  // 写操作已成功后，列表刷新失败不得吞掉写入结果；
  // 刷新错误由响应拦截器的全局横幅呈现。
  async function refreshMineBestEffort(): Promise<void> {
    try {
      await fetchMine()
    } catch {
      // 非致命：列表将保持旧数据直至下次加载
    }
  }

  async function accept(
    dispatchId: number,
    idempotencyKey: string,
    onReplay?: () => void,
  ): Promise<DispatchRecordOut> {
    const session = auth.sessionGeneration
    const res = await acceptDispatchApi(dispatchId, idempotencyKey, onReplay)
    if (session !== auth.sessionGeneration) throw new Error('STALE_SESSION')
    upsertLocal(res)
    await refreshMineBestEffort()
    return res
  }

  async function reject(
    dispatchId: number,
    rejectReason: string,
    idempotencyKey: string,
    onReplay?: () => void,
  ): Promise<DispatchRecordOut> {
    const session = auth.sessionGeneration
    const res = await rejectDispatchApi(dispatchId, rejectReason, idempotencyKey, onReplay)
    if (session !== auth.sessionGeneration) throw new Error('STALE_SESSION')
    upsertLocal(res)
    await refreshMineBestEffort()
    return res
  }

  async function escalate(dispatchId: number, escalateReason: string): Promise<DispatchRecordOut> {
    const session = auth.sessionGeneration
    const res = await escalateDispatchApi(dispatchId, escalateReason)
    if (session !== auth.sessionGeneration) throw new Error('STALE_SESSION')
    upsertLocal(res)
    await refreshMineBestEffort()
    return res
  }

  async function complete(
    dispatchId: number,
    payload: CompleteRepairPayload,
    idempotencyKey: string,
    onReplay?: () => void,
  ): Promise<CompleteRepairResponseOut> {
    const session = auth.sessionGeneration
    const res = await completeDispatchApi(dispatchId, payload, idempotencyKey, onReplay)
    if (session !== auth.sessionGeneration) throw new Error('STALE_SESSION')
    upsertLocal(res.dispatch)
    lastCompletion.value = { session, dispatch: res.dispatch }
    await refreshMineBestEffort()
    return res
  }

  function upsertLocal(record: DispatchRecordOut): void {
    const idx = myDispatches.value.findIndex((d) => d.id === record.id)
    if (idx >= 0) {
      myDispatches.value[idx] = record
    } else {
      myDispatches.value = [record, ...myDispatches.value]
    }
  }

  return {
    myDispatches,
    lastCompletion,
    total,
    loading,
    fetchMine,
    accept,
    reject,
    escalate,
    complete,
  }
})
