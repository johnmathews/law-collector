// English and Dutch. The language is the one the reader picked (kept in localStorage),
// else the browser's first preference if it is Dutch, else English. <html lang> follows.
import { createI18n } from 'vue-i18n'

import en, { type MessageSchema } from './en'
import nl from './nl'

export const LOCALES = ['en', 'nl'] as const
export type Locale = (typeof LOCALES)[number]
export const STORAGE_KEY = 'lawc.locale'

/** The BCP 47 tag for dates and numbers: British English writes "15 December 2026". */
export const FORMAT_TAG: Record<Locale, string> = { en: 'en-GB', nl: 'nl-NL' }

export function isLocale(value: unknown): value is Locale {
  return typeof value === 'string' && (LOCALES as readonly string[]).includes(value)
}

export function detectLocale(stored: string | null, preferred: readonly string[]): Locale {
  if (isLocale(stored)) return stored
  for (const tag of preferred) {
    const language = tag.toLowerCase().split('-')[0]
    if (isLocale(language)) return language
  }
  return 'en'
}

function storedLocale(): string | null {
  try {
    return window.localStorage.getItem(STORAGE_KEY)
  } catch {
    return null
  }
}

export const i18n = createI18n<[MessageSchema], Locale, false>({
  legacy: false,
  locale: detectLocale(storedLocale(), typeof navigator === 'undefined' ? [] : navigator.languages),
  fallbackLocale: 'en',
  messages: { en, nl },
})

export function currentLocale(): Locale {
  return i18n.global.locale.value
}

export function applyLocale(locale: Locale): void {
  i18n.global.locale.value = locale
  document.documentElement.lang = locale
}

/** Switch language and remember the choice for the next visit. */
export function setLocale(locale: Locale): void {
  applyLocale(locale)
  try {
    window.localStorage.setItem(STORAGE_KEY, locale)
  } catch {
    // Private mode may refuse storage; the switch still holds for this visit.
  }
}
