// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AxiosError, AxiosHeaders, type AxiosAdapter, type AxiosResponse } from 'axios'
import { apiClient, registerUnauthorizedHandler } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'

let originalAdapter: typeof apiClient.defaults.adapter
let savedAuth: ReturnType<typeof useAuthStore>['$state']
let savedBanner: ReturnType<typeof useErrorBannerStore>['$state']
let savedStorage: Array<[string, string]>
const disposers: Array<() => void> = []

const unauthorized: AxiosAdapter = async config => {
  const response: AxiosResponse = {
    data: {}, status: 401, statusText: 'Unauthorized', headers: new AxiosHeaders(), config,
  }
  throw new AxiosError('Unauthorized', undefined, config, undefined, response)
}

function register(handler: () => void): () => void {
  const dispose = registerUnauthorizedHandler(handler)
  disposers.push(dispose)
  return dispose
}

async function requestUnauthorized(): Promise<void> {
  await expect(apiClient.get('/tickets')).rejects.toMatchObject({
    httpStatus: 401, error: { code: 'TOKEN_INVALID' },
  })
}

beforeEach(() => {
  originalAdapter = apiClient.defaults.adapter
  savedAuth = { ...useAuthStore(pinia).$state }
  savedBanner = { ...useErrorBannerStore(pinia).$state }
  savedStorage = Array.from({ length: sessionStorage.length }, (_, index) => {
    const key = sessionStorage.key(index)!
    return [key, sessionStorage.getItem(key)!] as [string, string]
  })
  apiClient.defaults.adapter = unauthorized
})

afterEach(() => {
  disposers.splice(0).reverse().forEach(dispose => dispose())
  apiClient.defaults.adapter = originalAdapter
  Object.assign(useAuthStore(pinia).$state, savedAuth)
  Object.assign(useErrorBannerStore(pinia).$state, savedBanner)
  sessionStorage.clear()
  savedStorage.forEach(([key, value]) => sessionStorage.setItem(key, value))
})

describe('unauthorized handler registration lifecycle', () => {
  it('keeps B active after disposing A and does not resurrect A after disposing B', async () => {
    const fallback = vi.fn()
    const handlerA = vi.fn()
    const handlerB = vi.fn()
    register(fallback)
    const disposeA = register(handlerA)
    const disposeB = register(handlerB)

    disposeA()
    await requestUnauthorized()
    expect(handlerA).not.toHaveBeenCalled()
    expect(handlerB).toHaveBeenCalledTimes(1)
    expect(fallback).not.toHaveBeenCalled()

    disposeB()
    await requestUnauthorized()
    expect(handlerA).not.toHaveBeenCalled()
    expect(handlerB).toHaveBeenCalledTimes(1)
    expect(fallback).toHaveBeenCalledTimes(1)
  })

  it('restores active A when B is disposed and repeated disposal is harmless', async () => {
    const fallback = vi.fn()
    const handlerA = vi.fn()
    const handlerB = vi.fn()
    register(fallback)
    const disposeA = register(handlerA)
    const disposeB = register(handlerB)

    await requestUnauthorized()
    expect(handlerB).toHaveBeenCalledTimes(1)
    expect(handlerA).not.toHaveBeenCalled()

    disposeB()
    disposeB()
    await requestUnauthorized()
    expect(handlerA).toHaveBeenCalledTimes(1)
    expect(handlerB).toHaveBeenCalledTimes(1)
    expect(fallback).not.toHaveBeenCalled()

    disposeA()
    disposeA()
    await requestUnauthorized()
    expect(handlerA).toHaveBeenCalledTimes(1)
    expect(fallback).toHaveBeenCalledTimes(1)
  })

  it('removes only the selected registration when the same callback is registered twice', async () => {
    const fallback = vi.fn()
    const handler = vi.fn()
    register(fallback)
    const disposeA = register(handler)
    const disposeB = register(handler)

    disposeA()
    disposeA()
    await requestUnauthorized()
    expect(handler).toHaveBeenCalledTimes(1)
    expect(fallback).not.toHaveBeenCalled()

    disposeB()
    await requestUnauthorized()
    expect(handler).toHaveBeenCalledTimes(1)
    expect(fallback).toHaveBeenCalledTimes(1)
  })
})
