// Why a watch stopped, in our own words. The API's `disabled_reason` is English for
// developers (src/lawc/webhooks/delivery.py, `_disable`), so the app recognises the
// reasons it knows and says them in the reader's language, with a general line for any
// other. The API stores the reason when a watch stops, with the product's name of that day in
// it, so never match on the name: a watch stopped before a rename must still be recognised.

export type StopReason = 'gone' | 'failing' | 'other'

export const STOP_TEXT: Record<StopReason, string> = {
  gone: 'watches.stoppedGone',
  failing: 'watches.stoppedFailing',
  other: 'watches.stoppedOther',
}

export function stopReason(reason: string | null): StopReason {
  if (!reason) return 'other'
  // "Disabled on <day>: <url> answered 410 Gone, which asks <the product> to stop sending."
  if (/answered 410 Gone/.test(reason)) return 'gone'
  // "Disabled on <day>: every request to <url> failed for about three days (all 8 attempts
  // of delivery …)" or "none of the 8 attempts of delivery … succeeded (…)".
  if (/attempts of delivery/.test(reason)) return 'failing'
  return 'other'
}
