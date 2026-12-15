import { describe, expect, it } from 'vitest'

import { checkLabel, checkSignIn, checkUrl, checkWatch, LIMITS, watchBody, type WatchForm } from '@/lib/validation'

const FORM: WatchForm = {
  key_prefix: 'abcdefabcdef',
  url: 'https://hooks.example.com/law',
  description: '',
  jurisdiction: '',
  source: '',
  type: '',
}

describe('checkUrl', () => {
  it.each([
    ['', 'watchNew.errors.urlRequired'],
    ['   ', 'watchNew.errors.urlRequired'],
    ['http://hooks.example.com/law', 'watchNew.errors.urlHttps'],
    ['hooks.example.com/law', 'watchNew.errors.urlHttps'],
    ['https://', 'watchNew.errors.urlInvalid'],
    ['https://localhost/law', 'watchNew.errors.urlInvalid'],
    ['https://me:secret@hooks.example.com/law', 'watchNew.errors.urlCredentials'],
    ['https://hooks.example.com/law#part', 'watchNew.errors.urlFragment'],
    [`https://hooks.example.com/${'a'.repeat(LIMITS.url)}`, 'watchNew.errors.tooLong'],
  ])('refuses %j with %s', (url, key) => {
    expect(checkUrl(url)?.key).toBe(key)
  })

  it('accepts a whole https URL, with a query and a port', () => {
    expect(checkUrl('https://hooks.example.com/law')).toBeNull()
    expect(checkUrl(' https://hooks.example.com:8443/law?team=legal ')).toBeNull()
  })
})

describe('checkWatch', () => {
  it('passes a complete form', () => {
    expect(checkWatch(FORM)).toEqual({})
  })

  it('names every field at fault, with the limit for one that is too long', () => {
    const problems = checkWatch({
      ...FORM,
      key_prefix: '',
      url: 'ftp://x',
      description: 'd'.repeat(LIMITS.description + 1),
      source: 's'.repeat(LIMITS.source + 1),
      type: 't'.repeat(LIMITS.type + 1),
    })
    expect(problems.key_prefix?.key).toBe('watchNew.errors.keyRequired')
    expect(problems.url?.key).toBe('watchNew.errors.urlHttps')
    expect(problems.description).toEqual({ key: 'watchNew.errors.tooLong', params: { max: 200 } })
    expect(problems.source).toEqual({ key: 'watchNew.errors.tooLong', params: { max: 64 } })
    expect(problems.type).toEqual({ key: 'watchNew.errors.tooLong', params: { max: 200 } })
  })
})

describe('watchBody', () => {
  it('trims the values and leaves an empty filter out, meaning any', () => {
    expect(watchBody({ ...FORM, url: ' https://hooks.example.com/law ', description: ' rent law ', jurisdiction: 'NL' })).toEqual({
      key_prefix: 'abcdefabcdef',
      url: 'https://hooks.example.com/law',
      description: 'rent law',
      jurisdiction: 'NL',
      source: undefined,
      type: undefined,
    })
  })
})

describe('checkLabel and checkSignIn', () => {
  it('allow an empty label and refuse one over the limit', () => {
    expect(checkLabel('')).toBeNull()
    expect(checkLabel('x'.repeat(LIMITS.label))).toBeNull()
    expect(checkLabel('x'.repeat(LIMITS.label + 1))).toEqual({ key: 'keys.form.nameTooLong', params: { max: 100 } })
  })

  it('need both an email and a password', () => {
    expect(checkSignIn('', '')).toEqual({ email: { key: 'signIn.emailRequired' }, password: { key: 'signIn.passwordRequired' } })
    expect(checkSignIn('demo@example.com', 'demo-password')).toEqual({})
  })
})
