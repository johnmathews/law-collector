import { describe, expect, it } from 'vitest'

import { ApiError, NETWORK_ERROR } from '@/api/client'
import { i18n } from '@/i18n'
import { errorMessage, errorNotice, fieldProblems } from '@/lib/errors'

function translate(locale: 'en' | 'nl') {
  i18n.global.locale.value = locale
  return (key: string, params?: Record<string, unknown>) => i18n.global.t(key, params ?? {})
}

describe('errorMessage and errorNotice', () => {
  it('give our own copy for each known problem type, in both languages', () => {
    const en = translate('en')
    expect(errorNotice(new ApiError(401, 'sign-in-failed', ''), en, 'en')).toEqual({
      title: "We couldn't sign you in",
      body: 'Check your email address and password and try again.',
    })
    expect(errorMessage(new ApiError(409, 'key-limit-reached', ''), en, 'en')).toMatch(/Revoke one/)
    expect(errorMessage(new ApiError(0, NETWORK_ERROR, ''), en, 'en')).toMatch(/connection/)
    const nl = translate('nl')
    expect(errorNotice(new ApiError(401, 'sign-in-failed', ''), nl, 'nl').title).toBe('We konden je niet inloggen')
    expect(errorMessage(new ApiError(503, 'webhooks-unavailable', ''), nl, 'nl')).toBe(
      'Volgopdrachten staan uit op deze server. De wijzigingenfeed werkt wel.',
    )
  })

  it('say how long a throttled sign-in must wait, in whole minutes rounded up', () => {
    const error = new ApiError(429, 'sign-in-throttled', '', [], 241)
    expect(errorNotice(error, translate('en'), 'en')).toEqual({
      title: 'Too many attempts to sign in',
      body: 'Try again in 5 minutes.',
    })
    expect(errorMessage(error, translate('nl'), 'nl')).toBe('Probeer het over 5 minuten opnieuw.')
    const soon = new ApiError(429, 'sign-in-throttled', '', [], 1)
    expect(errorMessage(soon, translate('en'), 'en')).toBe('Try again in 1 minute.')
  })

  it('fall back by status for a type they do not know, and use the action heading given', () => {
    const en = translate('en')
    expect(errorMessage(new ApiError(503, 'query-timeout', ''), en, 'en')).toMatch(/briefly unavailable/)
    expect(errorMessage(new ApiError(500, 'unexpected', ''), en, 'en')).toMatch(/on our side/)
    expect(errorMessage(new ApiError(418, 'teapot', ''), en, 'en')).toMatch(/Something went wrong/)
    expect(errorMessage(new Error('boom'), en, 'en')).toMatch(/Something went wrong/)
    expect(errorNotice(new Error('boom'), en, 'en', "We couldn't revoke the key").title).toBe(
      "We couldn't revoke the key",
    )
  })
})

describe('fieldProblems', () => {
  it('maps each refused field to our own rule, never the API English', () => {
    const error = new ApiError(422, 'invalid-request', '', [
      { location: 'body.url', message: 'is not a URL law-collector sends webhooks to' },
      { location: 'body.url', message: 'second' },
      { location: 'body.key_prefix', message: 'is a revoked key' },
      { location: 'body.source', message: 'is not a source law-collector has' },
      { location: 'body.work_ids', message: 'names withdrawn works' },
    ])
    expect(fieldProblems(error)).toEqual({
      url: { key: 'watchNew.errors.urlPublic' },
      key_prefix: { key: 'watchNew.errors.keyRevoked' },
      source: { key: 'watchNew.errors.notCovered' },
      work_ids: { key: 'watchNew.errors.check' },
    })
    expect(fieldProblems(new Error('x'))).toEqual({})
  })
})
