import { describe, expect, it } from 'vitest'

import { formatDay, formatNumber, formatWait, utcToday } from '@/lib/format'
import { safeNext } from '@/router'

describe('formatting', () => {
  it('writes dates out in either language', () => {
    expect(formatDay('2026-12-15', 'en')).toBe('15 December 2026')
    expect(formatDay('2026-12-15', 'nl')).toBe('15 december 2026')
    expect(formatDay('2026-12-15', 'en', true)).toBe('15 Dec')
  })

  it('groups numbers per language', () => {
    expect(formatNumber(12345, 'en')).toBe('12,345')
    expect(formatNumber(12345, 'nl')).toBe('12.345')
  })

  it('says a wait in whole minutes, rounded up, at least one', () => {
    expect(formatWait(45, 'en')).toBe('1 minute')
    expect(formatWait(61, 'en')).toBe('2 minutes')
    expect(formatWait(900, 'nl')).toBe('15 minuten')
  })

  it('takes the quota day in UTC', () => {
    expect(utcToday(new Date('2026-12-15T23:30:00-02:00'))).toBe('2026-12-16')
  })
})

describe('safeNext', () => {
  it('allows only a path inside the app', () => {
    expect(safeNext('/keys')).toBe('/keys')
    expect(safeNext('//evil.example/x')).toBeNull()
    expect(safeNext('https://evil.example')).toBeNull()
    expect(safeNext(['/keys'])).toBeNull()
    expect(safeNext(undefined)).toBeNull()
  })
})
