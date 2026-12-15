// Turns an API failure into words for the reader, in their language. The API's `detail`
// is English and written for developers, so known problem types get our own copy
// (brand/design-system/project/voice.md); anything else falls back by status.
import { ApiError, NETWORK_ERROR } from '@/api/client'
import type { Locale } from '@/i18n'

import { formatWait } from './format'
import type { FieldProblem } from './validation'

type Translate = (key: string, params?: Record<string, unknown>) => string

const MESSAGES: Record<string, string> = {
  'sign-in-failed': 'errors.signInFailed',
  'not-signed-in': 'errors.notSignedIn',
  'csrf-check-failed': 'errors.csrfCheckFailed',
  'unknown-key': 'errors.unknownKey',
  'key-limit-reached': 'errors.keyLimitReached',
  'unknown-watch': 'errors.unknownWatch',
  'watch-limit-reached': 'errors.watchLimitReached',
  'webhooks-unavailable': 'errors.webhooksUnavailable',
  'invalid-request': 'errors.invalidRequest',
  'service-unavailable': 'errors.serviceUnavailable',
  'internal-error': 'errors.internalError',
  [NETWORK_ERROR]: 'errors.network',
}

/** One or two sentences: what happened, then what to do. */
export function errorMessage(error: unknown, t: Translate, locale: Locale): string {
  if (!(error instanceof ApiError)) return t('errors.generic')
  if (error.type === 'sign-in-throttled') {
    return t('errors.signInThrottled', { wait: formatWait(error.retryAfter ?? 60, locale) })
  }
  const key = MESSAGES[error.type]
  if (key) return t(key)
  if (error.status === 503) return t('errors.serviceUnavailable')
  if (error.status >= 500) return t('errors.internalError')
  return t('errors.generic')
}

/** An error Notice's heading and body. `title` is the heading for this action's failure. */
export function errorNotice(
  error: unknown,
  t: Translate,
  locale: Locale,
  title = t('errors.title'),
): { title: string; body: string } {
  if (error instanceof ApiError && error.type === 'sign-in-failed') {
    return { title: t('errors.signInFailedTitle'), body: errorMessage(error, t, locale) }
  }
  if (error instanceof ApiError && error.type === 'sign-in-throttled') {
    return { title: t('errors.signInThrottledTitle'), body: errorMessage(error, t, locale) }
  }
  return { title, body: errorMessage(error, t, locale) }
}

/** The rule each refused watch field broke, in our own words (WatchForm, TextField). The
 *  form checks the formats first, so what the API refuses here is what only it can know. */
const FIELD_RULES: Record<string, string> = {
  key_prefix: 'watchNew.errors.keyRevoked',
  url: 'watchNew.errors.urlPublic',
  jurisdiction: 'watchNew.errors.notCovered',
  source: 'watchNew.errors.notCovered',
}

/** The fields a 422 named, by field name (`body.url` → `url`). */
export function fieldProblems(error: unknown): Record<string, FieldProblem> {
  if (!(error instanceof ApiError)) return {}
  const fields: Record<string, FieldProblem> = {}
  for (const item of error.fieldErrors) {
    const name = item.location.split('.').pop() ?? item.location
    fields[name] ??= { key: FIELD_RULES[name] ?? 'watchNew.errors.check' }
  }
  return fields
}
