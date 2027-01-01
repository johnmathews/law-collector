// The product's name in everything the web app shows. `app.name` in src/i18n/en.ts holds
// it; every other message links to it, so a rename is one edit here (the other copies, and
// what the API serves, are checked in tests/api/test_product_name.py).
import { describe, expect, it } from 'vitest'

import { i18n, LOCALES } from '@/i18n'
import en from '@/i18n/en'

import shell from '../../index.html?raw'

const FORMER_NAME = /law[-_ ]?collector/i
const NAME = en.app.name
const SOURCES = import.meta.glob<string>(['../**/*.{ts,vue,css}', '!../__tests__/**'], {
  query: '?raw',
  import: 'default',
  eager: true,
})

type Tree = { [key: string]: string | Tree }

function keys(tree: Tree, prefix = ''): string[] {
  return Object.entries(tree).flatMap(([key, value]) =>
    typeof value === 'string' ? [prefix + key] : keys(value, `${prefix}${key}.`),
  )
}

describe("the product's name", () => {
  it('is never a former one in the app: no message, component, style or page title', () => {
    expect(Object.keys(SOURCES).length).toBeGreaterThan(20)
    const found = Object.keys(SOURCES).filter((path) => FORMER_NAME.test(SOURCES[path]!))
    expect(found).toEqual([])
    expect(shell).not.toMatch(FORMER_NAME)
    expect(shell).toContain(`<title>${NAME}</title>`)
  })

  it('is written once: every other message links to app.name', () => {
    const copies = Object.entries(SOURCES)
      .filter(([path]) => !path.endsWith('.css'))
      .flatMap(([path, text]) => text.split('\n').map((line) => [path, line.trim()] as const))
      .filter(([, line]) => line.includes(NAME))
    expect(copies).toEqual([['../i18n/en.ts', `name: '${NAME}',`]])
  })

  it('reads naturally where a message uses it, in both languages', () => {
    const t = i18n.global.t
    const said = (locale: (typeof LOCALES)[number]) =>
      keys(en)
        .filter((key) => key !== 'app.name')
        .map((key) => t(key, {}, { locale, missingWarn: false }))
        .filter((text) => text.includes(NAME))
    expect(said('en')).toEqual([
      `${NAME} is briefly unavailable. Try again in a minute.`,
      `We couldn't reach ${NAME}. Check your connection and try again.`,
      `A key lets your code read Dutch and EU law from ${NAME}. Keep it secret, like a password.`,
    ])
    expect(said('nl')).toEqual([
      `${NAME} is even niet bereikbaar. Probeer het over een minuut opnieuw.`,
      `We konden ${NAME} niet bereiken. Controleer je verbinding en probeer het opnieuw.`,
      `Met een sleutel leest je code Nederlands en Europees recht uit ${NAME}. Houd hem geheim, net als een wachtwoord.`,
    ])
  })
})
