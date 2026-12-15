// Dates written out ("15 December 2026", "15 december 2026") and numbers grouped, in the
// reader's language. Times are shown in the reader's own time zone; a usage day is a UTC
// day, so it is formatted in UTC.
import { FORMAT_TAG, type Locale } from '@/i18n'

export function formatDate(iso: string, locale: Locale): string {
  return new Intl.DateTimeFormat(FORMAT_TAG[locale], {
    day: 'numeric',
    month: 'long',
    year: 'numeric',
  }).format(new Date(iso))
}

/** A UTC day (`2026-12-15`) written out; `short` leaves out the year and abbreviates. */
export function formatDay(day: string, locale: Locale, short = false): string {
  return new Intl.DateTimeFormat(FORMAT_TAG[locale], {
    day: 'numeric',
    month: short ? 'short' : 'long',
    year: short ? undefined : 'numeric',
    timeZone: 'UTC',
  }).format(new Date(`${day}T00:00:00Z`))
}

export function formatNumber(value: number, locale: Locale): string {
  return new Intl.NumberFormat(FORMAT_TAG[locale]).format(value)
}

/** How long to wait, in whole minutes rounded up (at least one), as SignIn asks. */
export function formatWait(seconds: number, locale: Locale): string {
  const minutes = Math.max(1, Math.ceil(seconds / 60))
  return new Intl.NumberFormat(FORMAT_TAG[locale], {
    style: 'unit',
    unit: 'minute',
    unitDisplay: 'long',
  }).format(minutes)
}

/** A time with its zone's name, in the reader's own zone: "16:40 CET". */
export function formatTime(iso: string, locale: Locale): string {
  return new Intl.DateTimeFormat(FORMAT_TAG[locale], {
    hour: '2-digit',
    minute: '2-digit',
    timeZoneName: 'short',
  }).format(new Date(iso))
}

/** Today's UTC day as `YYYY-MM-DD`: the API's quota day. */
export function utcToday(now: Date = new Date()): string {
  return now.toISOString().slice(0, 10)
}
