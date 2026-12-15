// The forms' own checks, the same limits the API enforces (src/lawc/webhooks/schemas.py,
// src/lawc/api/routes/account.py), so most mistakes are caught before a request. Each
// error is a message key and its parameters; the view translates it.

export interface FieldProblem {
  key: string
  params?: Record<string, unknown>
}

export type Problems<F extends string> = Partial<Record<F, FieldProblem>>

export const LIMITS = {
  label: 100,
  url: 2048,
  description: 200,
  source: 64,
  type: 200,
} as const

export function checkLabel(label: string): FieldProblem | null {
  return label.trim().length > LIMITS.label
    ? { key: 'keys.form.nameTooLong', params: { max: LIMITS.label } }
    : null
}

export function checkSignIn(email: string, password: string): Problems<'email' | 'password'> {
  const problems: Problems<'email' | 'password'> = {}
  if (!email.trim()) problems.email = { key: 'signIn.emailRequired' }
  if (!password) problems.password = { key: 'signIn.passwordRequired' }
  return problems
}

export interface WatchForm {
  key_prefix: string
  url: string
  description: string
  jurisdiction: string
  source: string
  type: string
}

export type WatchField = keyof WatchForm

export function checkUrl(raw: string): FieldProblem | null {
  const url = raw.trim()
  if (!url) return { key: 'watchNew.errors.urlRequired' }
  if (url.length > LIMITS.url) return { key: 'watchNew.errors.tooLong', params: { max: LIMITS.url } }
  if (!/^https:\/\//i.test(url)) return { key: 'watchNew.errors.urlHttps' }
  let parsed: URL
  try {
    parsed = new URL(url)
  } catch {
    return { key: 'watchNew.errors.urlInvalid' }
  }
  if (!parsed.hostname || !parsed.hostname.includes('.')) return { key: 'watchNew.errors.urlInvalid' }
  if (parsed.username || parsed.password) return { key: 'watchNew.errors.urlCredentials' }
  if (url.includes('#')) return { key: 'watchNew.errors.urlFragment' }
  return null
}

function tooLong(value: string, max: number): FieldProblem | null {
  return value.trim().length > max ? { key: 'watchNew.errors.tooLong', params: { max } } : null
}

export function checkWatch(form: WatchForm): Problems<WatchField> {
  const problems: Problems<WatchField> = {}
  if (!form.key_prefix) problems.key_prefix = { key: 'watchNew.errors.keyRequired' }
  const url = checkUrl(form.url)
  if (url) problems.url = url
  for (const field of ['description', 'source', 'type'] as const) {
    const problem = tooLong(form[field], LIMITS[field])
    if (problem) problems[field] = problem
  }
  return problems
}

/** The request body: trimmed, and an empty optional field left out (meaning "any"). */
export function watchBody(form: WatchForm) {
  const optional = (value: string) => value.trim() || undefined
  return {
    key_prefix: form.key_prefix,
    url: form.url.trim(),
    description: optional(form.description),
    jurisdiction: optional(form.jurisdiction),
    source: optional(form.source),
    type: optional(form.type),
  }
}
