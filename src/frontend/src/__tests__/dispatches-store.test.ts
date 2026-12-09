import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { AxiosError, AxiosHeaders, type AxiosResponse } from 'axios'
import { createPinia, setActivePinia } from 'pinia'
import { apiClient } from '@/shared/api'
import { useDispatchesStore } from '@/stores/dispatches'
import type { CompleteRepairPayload } from '@/api/dispatches'

const originalAdapter = apiClient.defaults.adapter
beforeEach(() => { setActivePinia(createPinia()) })
afterEach(() => { apiClient.defaults.adapter = originalAdapter })

describe('dispatches store', () => {
  it('loads every page and reports the actual count', async () => {
    const pages: number[] = []
    apiClient.defaults.adapter = async config => {
      const page = Number(config.params.page)
      pages.push(page)
      const items = page === 1 ? Array.from({ length: 100 }, (_, id) => ({ id })) : [{ id: 100 }]
      return { data: { items, total: 101, page, page_size: 100 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const store = useDispatchesStore()
    await store.fetchMine()
    expect(pages).toEqual([1, 2])
    expect(store.myDispatches).toHaveLength(101)
    expect(store.total).toBe(101)
    expect(store.loading).toBe(false)
  })

  it.each([undefined, 'PENDING_ACCEPT'] as const)('keeps newer detail records when an older list finishes (status=%s)', async status => {
    const pending = { id: 3, ticket_id: 9, technician_account_id: 2, status: 'PENDING_ACCEPT' } as (ReturnType<typeof useDispatchesStore>['myDispatches'])[number]
    const accepted = { ...pending, status: 'ACCEPTED' } as const
    const another = { ...pending, id: 4 }
    const discovered = { ...accepted, id: 5 }
    const requests: unknown[] = []
    let releaseList!: (items: typeof pending[]) => void
    const staleList = new Promise<typeof pending[]>(resolve => { releaseList = resolve })
    apiClient.defaults.adapter = async config => {
      requests.push(config.params)
      const items = requests.length === 1 ? await staleList : [another]
      return { data: { items, total: items.length, page: 1, page_size: 100 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }

    const store = useDispatchesStore()
    store.myDispatches = [pending]
    const params = { status, ticket_id: 9, technician_account_id: 2 }
    const refresh = store.fetchMine(params)
    expect(store.loading).toBe(true)
    // The repair detail replaces the cached record or inserts one discovered by a cold read.
    store.myDispatches[0] = accepted
    store.myDispatches.push(discovered)
    releaseList([another, pending])
    await refresh

    const expected = status ? [another] : [another, accepted, discovered]
    expect(store.myDispatches).toEqual(expected)
    expect(store.total).toBe(expected.length)
    expect(store.loading).toBe(false)

    await store.fetchMine(params)
    expect(store.myDispatches).toEqual([another])
    expect(requests).toEqual(Array.from({ length: 2 }, () => ({ ...params, page: 1, page_size: 100 })))
  })

  it('retains a successful accept if refreshing the list fails', async () => {
    const requests: string[] = []
    apiClient.defaults.adapter = async config => {
      requests.push(`${config.method} ${config.url}`)
      if (config.method === 'get') {
        const response: AxiosResponse = { data: {}, status: 503, statusText: 'Unavailable', headers: new AxiosHeaders(), config }
        throw new AxiosError('unavailable', undefined, config, undefined, response)
      }
      return { data: { id: 3, status: 'ACCEPTED' }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const store = useDispatchesStore()
    const result = await store.accept(3, 'key-123456')
    expect(result.status).toBe('ACCEPTED')
    expect(store.myDispatches.map(item => item.id)).toEqual([3])
    expect(requests).toEqual(['post /dispatches/3/accept', 'get /dispatches'])
    expect(store.loading).toBe(false)
  })

  it('sends reject, escalate and complete payloads and refreshes each successful write', async () => {
    const calls: Array<{ method: string | undefined, url: string, body?: unknown, params?: unknown }> = []
    apiClient.defaults.adapter = async config => {
      const url = config.url ?? ''
      if (config.method === 'get') {
        calls.push({ method: config.method, url, params: config.params })
        return { data: { items: [{ id: 3, status: 'ACCEPTED' }], total: 1, page: 1, page_size: 100 }, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
      }
      calls.push({ method: config.method, url, body: JSON.parse(String(config.data)) })
      const dispatch = { id: 3, status: url.endsWith('/complete') ? 'COMPLETED' : 'ACCEPTED' }
      return { data: url.endsWith('/complete') ? { dispatch, ticket: { id: 1 }, repair_process_id: 4, material_usage_ids: [] } : dispatch, status: 200, statusText: 'OK', headers: new AxiosHeaders(), config }
    }
    const store = useDispatchesStore()
    await store.reject(3, '无法处理', 'key-123456')
    await store.escalate(3, '需支援')
    const payload: CompleteRepairPayload = { electrical_safety_checked: true, safety_checklist: { power_isolated: true, voltage_verified_zero: true, insulation_intact: true, grounding_connected: true, ppe_worn: true }, safety_note: '已核对', arrived_at: '2026-01-01T00:00:00Z', repair_summary: '已修复', materials: [] }
    const result = await store.complete(3, payload, 'key-abcdef')
    expect(calls).toEqual([
      { method: 'post', url: '/dispatches/3/reject', body: { reject_reason: '无法处理' } },
      { method: 'get', url: '/dispatches', params: { page: 1, page_size: 100 } },
      { method: 'post', url: '/dispatches/3/escalate', body: { escalate_reason: '需支援' } },
      { method: 'get', url: '/dispatches', params: { page: 1, page_size: 100 } },
      { method: 'post', url: '/dispatches/3/complete', body: payload },
      { method: 'get', url: '/dispatches', params: { page: 1, page_size: 100 } },
    ])
    expect(result.dispatch.status).toBe('COMPLETED')
  })
})
