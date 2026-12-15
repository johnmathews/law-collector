import { describe, expect, it, vi } from 'vitest'

import { ApiClient, ApiError, CSRF_HEADER, NETWORK_ERROR, UNEXPECTED_ERROR } from '@/api/client'

const SESSION = {
  account: { email: 'demo@example.com', username: 'demo', display_name: null, created_at: '2026-12-01T10:00:00Z' },
  csrf_token: 'csrf-123',
  expires_at: '2026-12-29T10:00:00Z',
  limits: { max_keys: 10 },
}

function json(body: unknown, status = 200, headers: Record<string, string> = {}): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': status >= 400 ? 'application/problem+json' : 'application/json', ...headers },
  })
}

function problem(slug: string, status: number, extra: Record<string, unknown> = {}, headers = {}): Response {
  return json({ type: `/problems/${slug}`, title: 'T', status, detail: `detail of ${slug}`, instance: '/x', ...extra }, status, headers)
}

function client(responses: Response[], onUnauthorized = vi.fn()) {
  const fetch = vi.fn<typeof globalThis.fetch>()
  for (const response of responses) fetch.mockResolvedValueOnce(response)
  return { api: new ApiClient({ fetch, onUnauthorized }), fetch, onUnauthorized }
}

function headersOf(fetch: ReturnType<typeof vi.fn>, call: number): Record<string, string> {
  return (fetch.mock.calls[call]![1] as RequestInit).headers as Record<string, string>
}

describe('ApiClient', () => {
  it('sends the CSRF token from the sign-in on unsafe requests only', async () => {
    const { api, fetch } = client([
      json(SESSION),
      json({ data: [] }),
      json({ key: 'lawc_abc_secret', prefix: 'abc', label: null, daily_quota: 1000 }, 201),
      new Response(null, { status: 204 }),
    ])
    await api.signIn('demo@example.com', 'demo-password')
    await api.listKeys()
    await api.createKey('ci')
    await api.revokeKey('abcdefabcdef')

    expect(headersOf(fetch, 0)[CSRF_HEADER]).toBeUndefined()
    expect(headersOf(fetch, 1)[CSRF_HEADER]).toBeUndefined()
    expect(headersOf(fetch, 2)[CSRF_HEADER]).toBe('csrf-123')
    expect(headersOf(fetch, 3)[CSRF_HEADER]).toBe('csrf-123')
    expect(fetch.mock.calls[3]![0]).toBe('/app/api/keys/abcdefabcdef')
    expect((fetch.mock.calls[2]![1] as RequestInit).credentials).toBe('same-origin')
    expect(JSON.parse((fetch.mock.calls[2]![1] as RequestInit).body as string)).toEqual({ label: 'ci' })
  })

  it('learns the CSRF token from GET /session after a reload', async () => {
    const { api, fetch } = client([json(SESSION), new Response(null, { status: 204 })])
    expect(await api.currentSession()).toEqual(SESSION)
    await api.deleteWatch(7)
    expect(headersOf(fetch, 1)[CSRF_HEADER]).toBe('csrf-123')
  })

  it('turns a problem into an ApiError with its slug, detail, fields and Retry-After', async () => {
    const { api } = client([
      problem('invalid-request', 422, { errors: [{ location: 'body.url', message: 'is not https' }] }),
    ])
    const error = await api.createWatch({ key_prefix: 'abcdefabcdef', url: 'http://x' }).catch((e: unknown) => e)
    expect(error).toBeInstanceOf(ApiError)
    expect(error).toMatchObject({
      status: 422,
      type: 'invalid-request',
      detail: 'detail of invalid-request',
      fieldErrors: [{ location: 'body.url', message: 'is not https' }],
      retryAfter: null,
    })
  })

  it('reads the sign-in throttle wait and does not treat a failed sign-in as a lost session', async () => {
    const { api, onUnauthorized } = client([
      problem('sign-in-throttled', 429, {}, { 'Retry-After': '240' }),
      problem('sign-in-failed', 401),
    ])
    await expect(api.signIn('a@b.c', 'x')).rejects.toMatchObject({ type: 'sign-in-throttled', retryAfter: 240 })
    await expect(api.signIn('a@b.c', 'x')).rejects.toMatchObject({ type: 'sign-in-failed', status: 401 })
    expect(onUnauthorized).not.toHaveBeenCalled()
  })

  it('on a 401 forgets the session and calls onUnauthorized', async () => {
    const { api, fetch, onUnauthorized } = client([
      json(SESSION),
      problem('not-signed-in', 401),
      problem('not-signed-in', 401),
    ])
    await api.signIn('demo@example.com', 'demo-password')
    expect(api.hasSession).toBe(true)
    await expect(api.listWatches()).rejects.toMatchObject({ type: 'not-signed-in' })
    expect(onUnauthorized).toHaveBeenCalledOnce()
    expect(api.hasSession).toBe(false)
    await expect(api.createKey(null)).rejects.toBeInstanceOf(ApiError)
    expect(headersOf(fetch, 2)[CSRF_HEADER]).toBeUndefined()
  })

  it('answers null at start-up without a session, without redirecting', async () => {
    const { api, onUnauthorized } = client([problem('not-signed-in', 401)])
    expect(await api.currentSession()).toBeNull()
    expect(onUnauthorized).not.toHaveBeenCalled()
  })

  it('maps a failed fetch to a network error and an HTML error page to an unexpected one', async () => {
    const fetch = vi.fn<typeof globalThis.fetch>()
    fetch.mockRejectedValueOnce(new TypeError('Failed to fetch'))
    fetch.mockResolvedValueOnce(new Response('<h1>Bad gateway</h1>', { status: 502, headers: { 'Content-Type': 'text/html' } }))
    const api = new ApiClient({ fetch })
    await expect(api.listKeys()).rejects.toMatchObject({ status: 0, type: NETWORK_ERROR })
    await expect(api.listKeys()).rejects.toMatchObject({ status: 502, type: UNEXPECTED_ERROR })
  })

  it('signs out after a 204, or a 401 (no session to end), forgetting the token', async () => {
    const { api } = client([json(SESSION), new Response(null, { status: 204 }), json(SESSION), problem('not-signed-in', 401)])
    await api.signIn('demo@example.com', 'demo-password')
    await api.signOut()
    expect(api.hasSession).toBe(false)
    await api.signIn('demo@example.com', 'demo-password')
    await api.signOut()
    expect(api.hasSession).toBe(false)
  })

  it('keeps the session and its token when signing out fails any other way', async () => {
    const { api, fetch, onUnauthorized } = client([
      json(SESSION),
      problem('csrf-check-failed', 403),
      problem('service-unavailable', 503),
      new Response(null, { status: 204 }),
    ])
    await api.signIn('demo@example.com', 'demo-password')
    await expect(api.signOut()).rejects.toMatchObject({ status: 403, type: 'csrf-check-failed' })
    await expect(api.signOut()).rejects.toMatchObject({ status: 503 })
    expect(api.hasSession).toBe(true)
    await api.deleteWatch(7)
    expect(headersOf(fetch, 3)[CSRF_HEADER]).toBe('csrf-123')
    expect(onUnauthorized).not.toHaveBeenCalled()
  })

  it('asks for 30 days of usage by default', async () => {
    const { api, fetch } = client([json({ prefix: 'abcdefabcdef', daily_quota: 1000, days: [] })])
    await api.keyUsage('abcdefabcdef')
    expect(fetch.mock.calls[0]![0]).toBe('/app/api/keys/abcdefabcdef/usage?days=30')
  })
})
