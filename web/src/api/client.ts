// A typed client for /app/api, the web app's own API (docs/web-app.md §8).
//
// - The session is an HttpOnly cookie the browser sends itself (same origin); the client
//   never sees it. It keeps the session's CSRF token, from the sign-in or GET /session,
//   and sends it in X-CSRF-Token with every unsafe request.
// - Errors are RFC 9457 problem details; each becomes an ApiError with the problem's
//   slug (`sign-in-throttled`), its detail, the fields it names and any Retry-After.
// - A 401 on anything but the sign-in itself means the session ended: the client forgets
//   the CSRF token and calls `onUnauthorized`, which sends the browser to sign-in.

import type {
  ApiKey,
  CreatedKey,
  FieldError,
  KeyUsage,
  Session,
  Watch,
  WatchCreate,
} from './types'

export const CSRF_HEADER = 'X-CSRF-Token'
const UNSAFE = new Set(['POST', 'PUT', 'PATCH', 'DELETE'])

/** The slug of a failure that never reached the API (offline, DNS, a dropped connection). */
export const NETWORK_ERROR = 'network'
/** The slug of an answer that was not a problem document (a proxy's HTML error page). */
export const UNEXPECTED_ERROR = 'unexpected'

export class ApiError extends Error {
  constructor(
    /** The HTTP status; 0 when the request never got an answer. */
    readonly status: number,
    /** The problem type's slug (`not-signed-in`), or NETWORK_ERROR / UNEXPECTED_ERROR. */
    readonly type: string,
    /** The API's own detail, in English; for logs and for fields without a translation. */
    readonly detail: string,
    readonly fieldErrors: FieldError[] = [],
    /** Seconds from the Retry-After header, when the answer had one. */
    readonly retryAfter: number | null = null,
  ) {
    super(detail)
    this.name = 'ApiError'
  }
}

export interface ApiClientOptions {
  /** Where /app/api is; the default suits the app served by the API itself. */
  base?: string
  fetch?: typeof fetch
  /** Called when a request answers 401 because the session ended. */
  onUnauthorized?: () => void
}

type Method = 'GET' | 'POST' | 'DELETE'

function slugOf(type: unknown): string {
  if (typeof type !== 'string') return UNEXPECTED_ERROR
  const slug = type.split('/').filter(Boolean).pop()
  return slug ?? UNEXPECTED_ERROR
}

function retryAfterOf(headers: Headers): number | null {
  const value = headers.get('Retry-After')
  if (value === null) return null
  const seconds = Number(value)
  if (Number.isFinite(seconds) && seconds >= 0) return Math.ceil(seconds)
  const at = Date.parse(value)
  return Number.isNaN(at) ? null : Math.max(0, Math.ceil((at - Date.now()) / 1000))
}

async function problemOf(response: Response): Promise<ApiError> {
  const retryAfter = retryAfterOf(response.headers)
  let body: Record<string, unknown> | null = null
  if ((response.headers.get('Content-Type') ?? '').includes('json')) {
    try {
      body = (await response.json()) as Record<string, unknown>
    } catch {
      body = null
    }
  }
  if (body === null) {
    return new ApiError(
      response.status,
      UNEXPECTED_ERROR,
      `The server answered ${response.status} without a problem document.`,
      [],
      retryAfter,
    )
  }
  const errors = Array.isArray(body.errors)
    ? (body.errors as unknown[])
        .filter((item): item is FieldError => typeof item === 'object' && item !== null)
        .map((item) => ({ location: String(item.location), message: String(item.message) }))
    : []
  return new ApiError(
    response.status,
    slugOf(body.type),
    typeof body.detail === 'string' ? body.detail : '',
    errors,
    retryAfter,
  )
}

export class ApiClient {
  private csrfToken: string | null = null
  private readonly base: string
  private readonly fetcher: typeof fetch
  onUnauthorized: () => void

  constructor(options: ApiClientOptions = {}) {
    this.base = options.base ?? '/app/api'
    this.fetcher = options.fetch ?? ((input, init) => fetch(input, init))
    this.onUnauthorized = options.onUnauthorized ?? (() => {})
  }

  /** Whether the client holds a CSRF token, that is, knows of a session. */
  get hasSession(): boolean {
    return this.csrfToken !== null
  }

  private async request<T>(
    method: Method,
    path: string,
    body?: unknown,
    { quiet = false }: { quiet?: boolean } = {},
  ): Promise<T> {
    const headers: Record<string, string> = { Accept: 'application/json' }
    if (body !== undefined) headers['Content-Type'] = 'application/json'
    if (UNSAFE.has(method) && this.csrfToken !== null) headers[CSRF_HEADER] = this.csrfToken
    let response: Response
    try {
      response = await this.fetcher(`${this.base}${path}`, {
        method,
        headers,
        body: body === undefined ? undefined : JSON.stringify(body),
        credentials: 'same-origin',
        cache: 'no-store',
      })
    } catch (error) {
      throw new ApiError(0, NETWORK_ERROR, error instanceof Error ? error.message : String(error))
    }
    if (!response.ok) {
      const error = await problemOf(response)
      // The sign-in's own 401 is a wrong password, and a quiet request (the start-up
      // session check) expects one: neither means a session just ended.
      const signingIn = method === 'POST' && path === '/session'
      if (error.status === 401 && !signingIn) {
        this.csrfToken = null
        if (!quiet) this.onUnauthorized()
      }
      throw error
    }
    if (response.status === 204) return undefined as T
    return (await response.json()) as T
  }

  // --- the session --------------------------------------------------------------- //

  async signIn(email: string, password: string): Promise<Session> {
    const session = await this.request<Session>('POST', '/session', { email, password })
    this.csrfToken = session.csrf_token
    return session
  }

  /** The signed-in session, or null when there is none (no redirect: used at start-up). */
  async currentSession(): Promise<Session | null> {
    try {
      const session = await this.request<Session>('GET', '/session', undefined, { quiet: true })
      this.csrfToken = session.csrf_token
      return session
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) return null
      throw error
    }
  }

  /** Ends the session. Signed out after a 204, or a 401 (there was none to end); any
   *  other failure keeps the session and its token, and throws, so the page can say so. */
  async signOut(): Promise<void> {
    try {
      await this.request<void>('DELETE', '/session', undefined, { quiet: true })
    } catch (error) {
      if (!(error instanceof ApiError && error.status === 401)) throw error
    }
    this.csrfToken = null
  }


  /** Forget the session without asking the API (after it said the session ended). */
  forget(): void {
    this.csrfToken = null
  }

  // --- keys ----------------------------------------------------------------------- //

  async listKeys(): Promise<ApiKey[]> {
    return (await this.request<{ data: ApiKey[] }>('GET', '/keys')).data
  }

  createKey(label: string | null): Promise<CreatedKey> {
    return this.request<CreatedKey>('POST', '/keys', { label })
  }

  revokeKey(prefix: string): Promise<void> {
    return this.request<void>('DELETE', `/keys/${encodeURIComponent(prefix)}`)
  }

  keyUsage(prefix: string, days = 30): Promise<KeyUsage> {
    return this.request<KeyUsage>('GET', `/keys/${encodeURIComponent(prefix)}/usage?days=${days}`)
  }

  // --- watches -------------------------------------------------------------------- //

  async listWatches(): Promise<Watch[]> {
    return (await this.request<{ data: Watch[] }>('GET', '/watches')).data
  }

  createWatch(watch: WatchCreate): Promise<Watch> {
    return this.request<Watch>('POST', '/watches', watch)
  }

  deleteWatch(id: number): Promise<void> {
    return this.request<void>('DELETE', `/watches/${id}`)
  }
}
