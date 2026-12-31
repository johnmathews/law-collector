import { describe, expect, it } from 'vitest'

import { detectLocale, i18n } from '@/i18n'
import en from '@/i18n/en'
import nl from '@/i18n/nl'

type Tree = { [key: string]: string | Tree }

function flatten(tree: Tree, prefix = ''): Record<string, string> {
  return Object.entries(tree).reduce<Record<string, string>>((all, [key, value]) => {
    const path = prefix ? `${prefix}.${key}` : key
    return typeof value === 'string' ? { ...all, [path]: value } : { ...all, ...flatten(value, path) }
  }, {})
}

const EN = flatten(en)
const NL = flatten(nl as Tree)
const placeholders = (text: string) => [...text.matchAll(/\{(\w+)\}/g)].map((m) => m[1]).sort()

describe('the English and Dutch copy', () => {
  it('have exactly the same keys', () => {
    expect(Object.keys(NL).sort()).toEqual(Object.keys(EN).sort())
  })

  it('use the same placeholders and the same number of plural forms in every message', () => {
    const differ = Object.keys(EN).filter(
      (key) =>
        placeholders(NL[key]!).join() !== placeholders(EN[key]!).join() ||
        NL[key]!.split('|').length !== EN[key]!.split('|').length,
    )
    expect(differ).toEqual([])
  })

  it('leave no message empty and no Dutch message the same as its English one by accident', () => {
    // Names that are the same in both languages: the product, and a code sample.
    const same = new Set(['app.name', 'watches.verify.example'])
    const empty = Object.keys(EN).filter((key) => !EN[key]!.trim() || !NL[key]!.trim())
    const untranslated = Object.keys(EN).filter((key) => !same.has(key) && NL[key] === EN[key])
    expect(empty).toEqual([])
    expect(untranslated).toEqual([])
  })

  it("never use the characters vue-i18n reads as syntax, outside placeholders, the product's name and literals like {'@'}", () => {
    const syntax = [...Object.entries(EN), ...Object.entries(NL)]
      .filter(([, text]) => /[{}@$|]/.test(text.replace(/@:\{'app\.name'\}|\{\w+\}|\{'[^']*'\}/g, '').replace(/ \| /g, '')))
      .map(([key]) => key)
    expect(syntax).toEqual([])
  })

  it("write a literal {'@'} as the character itself", () => {
    i18n.global.locale.value = 'en'
    expect(i18n.global.t('signIn.emailRequired')).toBe('Enter your email address, like name@example.com.')
    i18n.global.locale.value = 'nl'
    expect(i18n.global.t('signIn.emailRequired')).toBe('Vul je e-mailadres in, zoals naam@voorbeeld.nl.')
    i18n.global.locale.value = 'en'
  })
})

describe('detectLocale', () => {
  it('prefers the stored choice, then the first supported browser language, then English', () => {
    expect(detectLocale('nl', ['en-GB'])).toBe('nl')
    expect(detectLocale(null, ['nl-BE', 'en'])).toBe('nl')
    expect(detectLocale(null, ['de-DE', 'en-US'])).toBe('en')
    expect(detectLocale('fr', ['fr-FR'])).toBe('en')
    expect(detectLocale(null, [])).toBe('en')
  })
})
