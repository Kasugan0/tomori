// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { Message } from '@arco-design/web-vue'
import { flushPromises } from '@vue/test-utils'
import { AxiosError, AxiosHeaders, type AxiosAdapter, type AxiosResponse, type InternalAxiosRequestConfig } from 'axios'
import { apiClient, fetchAuthenticatedUrlBlobUrl, registerUnauthorizedHandler } from '@/shared/api'
import { pinia } from '@/stores/pinia'
import { useAuthStore } from '@/stores/auth'
import { useErrorBannerStore } from '@/stores/errorBanner'
import { router } from '@/router'
import type { AccountOut, RoleCode } from '@/shared/types'

type Pending = {
  config: InternalAxiosRequestConfig
  resolve: (response: AxiosResponse) => void
  reject: (error: AxiosError) => void
}

const pending: Pending[] = []
const disposeUnauthorizedHandlers: Array<() => void> = []
let originalAdapter: typeof apiClient.defaults.adapter
let savedAuth: ReturnType<typeof useAuthStore>['$state']
let savedBanner: ReturnType<typeof useErrorBannerStore>['$state']
let savedStorage: Array<[string, string]>
let savedPath: string
let savedTitle: string
const adapter: AxiosAdapter = (config) => new Promise((resolve, reject) => {
  pending.push({ config, resolve, reject })
})

function reply(request: Pending, data: unknown, status = 200): void {
  const response: AxiosResponse = { data, status, statusText: String(status), headers: new AxiosHeaders(), config: request.config }
  if (status >= 400) request.reject(new AxiosError('request failed', undefined, request.config, undefined, response))
  else request.resolve(response)
}

async function nextRequest(url: string): Promise<Pending> {
  await vi.waitFor(() => expect(pending.length).toBeGreaterThan(0))
  const request = pending.shift()!
  expect(request.config.url).toBe(url)
  return request
}

function account(role: RoleCode, username = role.toLowerCase()): AccountOut {
  return {
    id: 1, username, full_name: username, employee_no: null, phone: null, email: null,
    status: 'ACTIVE', role_code: role, skills: [], max_active_dispatch: 0, token_version: 1,
    manager_account_id: null, last_login_at: null, created_at: '2025-01-01',
  }
}

async function login(role: RoleCode, token = 'token'): Promise<void> {
  const auth = useAuthStore(pinia)
  const operation = auth.login(role.toLowerCase(), 'secret')
  const loginRequest = await nextRequest('/auth/login')
  expect(JSON.parse(String(loginRequest.config.data))).toEqual({ username: role.toLowerCase(), password: 'secret' })
  reply(loginRequest, { access_token: token, account: account(role) })
  const meRequest = await nextRequest('/auth/me')
  expect(meRequest.config.headers.get('Authorization')).toBe(`Bearer ${token}`)
  reply(meRequest, { account: account(role), role_code: role, scope_authorizations: [] })
  await operation
}

beforeEach(() => {
  originalAdapter = apiClient.defaults.adapter
  savedAuth = { ...useAuthStore(pinia).$state }
  savedBanner = { ...useErrorBannerStore(pinia).$state }
  savedStorage = Array.from({ length: sessionStorage.length }, (_, index) => {
    const key = sessionStorage.key(index)!
    return [key, sessionStorage.getItem(key)!] as [string, string]
  })
  savedPath = router.currentRoute.value.fullPath
  savedTitle = document.title
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
  pending.length = 0
  sessionStorage.clear()
  useAuthStore(pinia).clearSession()
  useErrorBannerStore(pinia).clear()
  apiClient.defaults.adapter = adapter
  disposeUnauthorizedHandlers.push(registerUnauthorizedHandler(() => {}))
})

afterEach(async () => {
  try {
    const auth = useAuthStore(pinia)
    Object.assign(auth.$state, savedAuth)
    if (auth.isAuthenticated) auth.meLoaded = true
    await router.replace(savedPath)
    await flushPromises()
  } finally {
    Object.assign(useAuthStore(pinia).$state, savedAuth)
    Object.assign(useErrorBannerStore(pinia).$state, savedBanner)
    sessionStorage.clear()
    savedStorage.forEach(([key, value]) => sessionStorage.setItem(key, value))
    document.title = savedTitle
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    apiClient.defaults.adapter = originalAdapter
    disposeUnauthorizedHandlers.splice(0).reverse().forEach(dispose => dispose())
  }
})

describe('auth session races', () => {
  it('clears top and bottom Arco messages from the DOM when the session is cleared', async () => {
    Message.info({ content: '顶部旧会话消息', duration: 0, position: 'top' })
    Message.warning({ content: '底部旧会话消息', duration: 0, position: 'bottom' })
    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('顶部旧会话消息')
      expect(document.body.textContent).toContain('底部旧会话消息')
    })
    useAuthStore(pinia).clearSession()
    await vi.waitFor(() => {
      expect(document.body.textContent).not.toContain('顶部旧会话消息')
      expect(document.body.textContent).not.toContain('底部旧会话消息')
    })
  })

  it('clears local credentials even if the logout request fails', async () => {
    await login('ADMIN')
    const auth = useAuthStore(pinia)
    const logout = auth.logout()
    const rejected = expect(logout).rejects.toMatchObject({ httpStatus: 503 })
    reply(await nextRequest('/auth/logout'), {}, 503)
    await rejected
    expect(auth.token).toBeNull()
    expect(auth.account).toBeNull()
    expect(sessionStorage.getItem('tomori_access_token')).toBeNull()
  })

  it('clears the partial session when profile loading fails after login', async () => {
    const auth = useAuthStore(pinia)
    const operation = auth.login('alice', 'secret')
    const rejected = expect(operation).rejects.toMatchObject({ httpStatus: 503 })
    reply(await nextRequest('/auth/login'), { access_token: 'new-token', account: account('ADMIN') })
    reply(await nextRequest('/auth/me'), {}, 503)
    await rejected
    expect(auth.isAuthenticated).toBe(false)
    expect(auth.account).toBeNull()
    expect(auth.roleCode).toBeNull()
    expect(auth.meLoaded).toBe(false)
    expect(sessionStorage.getItem('tomori_access_token')).toBeNull()
  })

  it('uses an empty scope when the profile response omits authorizations', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'token'
    const load = auth.loadMe()
    reply(await nextRequest('/auth/me'), { account: account('INSPECTOR'), role_code: 'INSPECTOR' })
    await load
    expect(auth.scopeAuthorizations).toEqual([])
    expect(auth.meLoaded).toBe(true)
    expect(auth.defaultHomeRoute).toBe('/inspection/new')
  })

  it('does not fetch a profile without a session', async () => {
    const auth = useAuthStore(pinia)
    await auth.loadMe()
    await auth.logout()
    expect(pending).toHaveLength(0)
    expect(auth.defaultHomeRoute).toBe('/login')
    expect(auth.isAuthenticated).toBe(false)
  })

  it('rejects a pending login after the session is cleared', async () => {
    const auth = useAuthStore(pinia)
    const operation = auth.login('alice', 'secret')
    const rejected = expect(operation).rejects.toThrow('STALE_SESSION')
    const request = await nextRequest('/auth/login')
    auth.clearSession()
    reply(request, { access_token: 'old', account: account('ADMIN') })
    await rejected
    expect(auth.token).toBeNull()
    expect(auth.account).toBeNull()
    expect(sessionStorage.getItem('tomori_access_token')).toBeNull()
    expect(pending).toHaveLength(0)
  })

  it('does not let an older logout clear a newer login', async () => {
    const auth = useAuthStore(pinia)
    await login('ADMIN', 'old')
    const logout = auth.logout()
    const oldLogout = await nextRequest('/auth/logout')
    expect(oldLogout.config.headers.get('Authorization')).toBe('Bearer old')
    await login('TECHNICIAN', 'new')
    const rejected = expect(logout).rejects.toThrow('STALE_SESSION')
    reply(oldLogout, {})
    await rejected
    expect(auth.token).toBe('new')
    expect(auth.roleCode).toBe('TECHNICIAN')
    expect(sessionStorage.getItem('tomori_access_token')).toBe('new')
  })
})

describe('router guards', () => {
  it('loads each authorized role route and rejects cross-role routes', async () => {
    await login('ADMIN')
    await router.push('/')
    expect(router.currentRoute.value.path).toBe('/dashboard')
    for (const path of ['/dashboard', '/tickets', '/tickets/5', '/dispatch', '/admin/regions', '/admin/points', '/admin/assets', '/admin/rules', '/admin/scopes', '/admin/accounts', '/audit', '/notifications']) {
      await router.push(path)
      expect(router.currentRoute.value.path).toBe(path)
    }
    await router.push('/inspection/new')
    expect(router.currentRoute.value.path).toBe('/403')
    await login('INSPECTOR')
    await router.push('/')
    expect(router.currentRoute.value.path).toBe('/inspection/new')
    for (const path of ['/inspection/new', '/tickets', '/tickets/5', '/notifications']) {
      await router.push(path)
      expect(router.currentRoute.value.path).toBe(path)
    }
    await router.push('/admin/rules')
    expect(router.currentRoute.value.path).toBe('/403')
    await login('TECHNICIAN')
    await router.push('/')
    expect(router.currentRoute.value.path).toBe('/repairs')
    for (const path of ['/repairs', '/repairs/3', '/notifications']) {
      await router.push(path)
      expect(router.currentRoute.value.path).toBe(path)
    }
    await router.push('/tickets/5')
    expect(router.currentRoute.value.path).toBe('/403')
  })

  it('redirects an anonymous protected route to login with its full destination', async () => {
    await router.push('/tickets?status=open')
    expect(router.currentRoute.value.path).toBe('/login')
    expect(router.currentRoute.value.query.redirect).toBe('/tickets?status=open')
  })

  it('routes an authenticated role to its home and denies a different role', async () => {
    await router.push('/login?setup=1')
    await login('TECHNICIAN')
    await router.push('/login')
    expect(router.currentRoute.value.path).toBe('/repairs')
    await router.push('/dashboard?view=all')
    expect(router.currentRoute.value.path).toBe('/403')
    expect(router.currentRoute.value.query.from).toBe('/dashboard?view=all')
  })

  it('clears an expired session on a 401 while loading the profile', async () => {
    await login('ADMIN')
    const auth = useAuthStore(pinia)
    auth.meLoaded = false
    const navigation = router.push('/dashboard')
    reply(await nextRequest('/auth/me'), {}, 401)
    await navigation
    expect(auth.token).toBeNull()
    expect(sessionStorage.getItem('tomori_access_token')).toBeNull()
    expect(router.currentRoute.value.path).toBe('/login')
    expect(router.currentRoute.value.query.redirect).toBe('/dashboard')
  })

  it('keeps the persisted role and session when profile loading fails with 503', async () => {
    await login('INSPECTOR')
    const auth = useAuthStore(pinia)
    auth.meLoaded = false
    const navigation = router.push('/inspection/new')
    reply(await nextRequest('/auth/me'), {}, 503)
    await navigation
    expect(router.currentRoute.value.path).toBe('/inspection/new')
    expect(auth.token).toBe('token')
    expect(auth.meLoaded).toBe(false)
    expect(useErrorBannerStore(pinia).banner?.httpStatus).toBe(503)
  })

  it('allows an anonymous unknown path to reach the 404 route', async () => {
    await router.push('/missing-page')
    expect(router.currentRoute.value.name).toBe('not-found')
    expect(router.currentRoute.value.path).toBe('/missing-page')
  })
})

describe('API response handling', () => {
  it('returns a successful idempotent replay with its response intact', async () => {
    const operation = apiClient.post('/tickets', { title: '现场故障' })
    const request = await nextRequest('/tickets')
    request.resolve({ data: { id: 5 }, status: 200, statusText: 'OK', headers: new AxiosHeaders({ 'x-idempotent-replay': 'true' }), config: request.config })
    const response = await operation
    expect(response.data).toEqual({ id: 5 })
    expect(response.headers['x-idempotent-replay']).toBe('true')
    expect(useErrorBannerStore(pinia).banner).toBeNull()
  })

  it('reports a non-Error rejection with a generic internal message', async () => {
    apiClient.defaults.adapter = async () => { throw 'failed' }
    await expect(apiClient.get('/tickets')).rejects.toMatchObject({ httpStatus: 500, error: { code: 'INTERNAL_ERROR', message: '未知前端错误' } })
    expect(useErrorBannerStore(pinia).banner?.code).toBe('INTERNAL_ERROR')
  })

  it('preserves the session for a 401 explicitly handled by the caller', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'current-session'
    const handler = vi.fn()
    disposeUnauthorizedHandlers.push(registerUnauthorizedHandler(handler))
    const operation = apiClient.get('/tickets', { metaFlags: { skipAuthRedirect: true } })
    const rejected = expect(operation).rejects.toMatchObject({ httpStatus: 401 })
    reply(await nextRequest('/tickets'), { error: { code: 'TOKEN_INVALID', message: '登录过期' } }, 401)
    await rejected
    expect(auth.token).toBe('current-session')
    expect(handler).not.toHaveBeenCalled()
    expect(useErrorBannerStore(pinia).banner).toBeNull()
  })

  it.each(['blob:existing', 'data:image/png;base64,AAAA'])('reuses inline media %s without another request', async source => {
    await expect(fetchAuthenticatedUrlBlobUrl(source)).resolves.toBe(source)
    expect(pending).toHaveLength(0)
  })

  it('fetches a relative protected media URL as a blob using the current session', async () => {
    useAuthStore(pinia).token = 'current-session'
    vi.stubGlobal('URL', class extends URL { static createObjectURL() { return 'blob:fetched' } })
    const operation = fetchAuthenticatedUrlBlobUrl('/evidence/5/raw')
    const request = await nextRequest('/evidence/5/raw')
    expect(request.config.headers.get('Authorization')).toBe('Bearer current-session')
    expect(request.config.responseType).toBe('blob')
    expect(request.config.metaFlags?.skipGlobalErrorBanner).toBe(true)
    reply(request, new Blob(['image']))
    await expect(operation).resolves.toBe('blob:fetched')
  })

  it('reports a network failure without discarding the authenticated session', async () => {
    const auth = useAuthStore(pinia)
    auth.token = 'current-session'
    const operation = apiClient.get('/tickets')
    const rejected = expect(operation).rejects.toMatchObject({ httpStatus: 503, error: { code: 'SERVICE_UNAVAILABLE' } })
    const request = await nextRequest('/tickets')
    request.reject(new AxiosError('Network Error', 'ERR_NETWORK', request.config))
    await rejected
    expect(auth.token).toBe('current-session')
    expect(useErrorBannerStore(pinia).banner).toMatchObject({ httpStatus: 503, code: 'SERVICE_UNAVAILABLE' })
  })

  it.each([[undefined, false], ['bad', false], ['valid-key-123', true]] as const)('handles the idempotency header %s before creating a ticket', async (key, preserved) => {
    const operation = apiClient.post('/tickets', { title: '现场故障' }, key ? { headers: { 'Idempotency-Key': key } } : undefined)
    const request = await nextRequest('/tickets')
    const actual = String(request.config.headers.get('Idempotency-Key'))
    if (preserved) expect(actual).toBe(key)
    else expect(actual).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i)
    reply(request, { id: 5 })
    await expect(operation).resolves.toMatchObject({ data: { id: 5 } })
  })

  it('reports a non-Axios adapter error as an internal error', async () => {
    apiClient.defaults.adapter = async () => { throw new Error('本地处理失败') }
    await expect(apiClient.get('/tickets')).rejects.toMatchObject({ httpStatus: 500, error: { code: 'INTERNAL_ERROR', message: '本地处理失败' } })
    expect(useErrorBannerStore(pinia).banner).toMatchObject({ code: 'INTERNAL_ERROR', message: '本地处理失败（请求编号：-）' })
  })

  it('uses the response request ID and a localized message when the server omits them from the error body', async () => {
    const operation = apiClient.get('/tickets')
    const rejected = expect(operation).rejects.toMatchObject({ httpStatus: 403, error: { code: 'FORBIDDEN_ROLE', request_id: 'req-header' } })
    const request = await nextRequest('/tickets')
    const response: AxiosResponse = { data: { error: { code: 'FORBIDDEN_ROLE' } }, status: 403, statusText: 'Forbidden', headers: new AxiosHeaders({ 'x-request-id': 'req-header' }), config: request.config }
    request.reject(new AxiosError('forbidden', undefined, request.config, undefined, response))
    await rejected
    expect(useErrorBannerStore(pinia).banner).toMatchObject({ code: 'FORBIDDEN_ROLE', requestId: 'req-header' })
    expect(useErrorBannerStore(pinia).banner?.message).toBe('你的角色无权执行此操作')
  })

  it.each([
    [403, 'FORBIDDEN_ROLE'], [404, 'RESOURCE_NOT_FOUND'], [409, 'VALIDATION_ERROR'], [413, 'IMAGE_SIZE_EXCEEDED'], [415, 'UNSUPPORTED_IMAGE_FORMAT'], [422, 'VALIDATION_ERROR'], [500, 'INTERNAL_ERROR'], [503, 'SERVICE_UNAVAILABLE'],
  ])('normalizes an unstructured HTTP %i response to %s', async (status, code) => {
    const operation = apiClient.get('/tickets')
    const rejected = expect(operation).rejects.toMatchObject({ httpStatus: status, error: { code } })
    reply(await nextRequest('/tickets'), {}, status)
    await rejected
    expect(useErrorBannerStore(pinia).banner).toMatchObject({ httpStatus: status, code })
  })

  it('honors a local error handler without publishing a global banner', async () => {
    const operation = apiClient.get('/tickets', { metaFlags: { skipGlobalErrorBanner: true } })
    const rejected = expect(operation).rejects.toMatchObject({ httpStatus: 409, error: { code: 'CONFLICT' } })
    reply(await nextRequest('/tickets'), { error: { code: 'CONFLICT', message: '冲突' } }, 409)
    await rejected
    expect(useErrorBannerStore(pinia).banner).toBeNull()
  })

  it('normalizes server errors and exposes the request id in the banner', async () => {
    const operation = apiClient.get('/tickets')
    const rejected = expect(operation).rejects.toMatchObject({ httpStatus: 403, error: { code: 'FORBIDDEN_ROLE', message: 'denied', request_id: 'req-7' } })
    reply(await nextRequest('/tickets'), { error: { code: 'FORBIDDEN_ROLE', message: 'denied', request_id: 'req-7' } }, 403)
    await rejected
    expect(useErrorBannerStore(pinia).banner).toMatchObject({ httpStatus: 403, message: 'denied', requestId: 'req-7' })
  })

  it('clears the session and invokes the registered handler on a current 401', async () => {
    await login('ADMIN')
    const handler = vi.fn()
    disposeUnauthorizedHandlers.push(registerUnauthorizedHandler(handler))
    const operation = apiClient.get('/tickets')
    const rejected = expect(operation).rejects.toMatchObject({ httpStatus: 401, error: { code: 'TOKEN_INVALID' } })
    const request = await nextRequest('/tickets')
    expect(request.config.headers.get('Authorization')).toBe('Bearer token')
    reply(request, {}, 401)
    await rejected
    expect(useAuthStore(pinia).token).toBeNull()
    expect(sessionStorage.getItem('tomori_role_code')).toBeNull()
    expect(handler).toHaveBeenCalledTimes(1)
    expect(useErrorBannerStore(pinia).banner).toBeNull()
  })

  it.each([200, 401])('rejects an old %i response without affecting the new session', async (status) => {
    await login('ADMIN', 'old')
    const operation = apiClient.get('/tickets')
    const rejected = expect(operation).rejects.toThrow('STALE_SESSION')
    const request = await nextRequest('/tickets')
    await login('TECHNICIAN', 'new')
    const handler = vi.fn()
    disposeUnauthorizedHandlers.push(registerUnauthorizedHandler(handler))
    reply(request, {}, status)
    await rejected
    expect(useAuthStore(pinia).token).toBe('new')
    expect(useAuthStore(pinia).roleCode).toBe('TECHNICIAN')
    expect(useErrorBannerStore(pinia).banner).toBeNull()
    expect(handler).not.toHaveBeenCalled()
  })
})
