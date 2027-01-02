// The JSON shapes of /app/api (src/lawc/api/routes/account.py, docs/web-app.md §8).
// Dates and times are ISO 8601 strings: times in UTC with an offset, days as YYYY-MM-DD.

export interface Account {
  email: string
  username: string | null
  display_name: string | null
  created_at: string
}

export interface Session {
  account: Account
  /** Sent back in X-CSRF-Token with every unsafe request. */
  csrf_token: string
  expires_at: string
  limits: Limits
}

export interface Limits {
  /** Keys that are not revoked an account may hold. */
  max_keys: number
}

export interface ApiKey {
  prefix: string
  label: string | null
  created_at: string
  revoked_at: string | null
  /** The UTC day the key was last used, or null if never. */
  last_used: string | null
  daily_quota: number
}

export interface CreatedKey {
  /** The whole key: in this answer only, never again. */
  key: string
  prefix: string
  label: string | null
  daily_quota: number
}

export interface UsageDay {
  day: string
  requests: number
  throttled: number
}

export interface KeyUsage {
  prefix: string
  daily_quota: number
  /** Every UTC day of the range, oldest first, zero on a quiet day. */
  days: UsageDay[]
}

export type WatchStatus = 'active' | 'disabled'

/** What a document is; `class` in the API. */
export type DocumentClass = 'legislation' | 'regulator_rules' | 'guidance' | 'publication'

export interface Watch {
  id: number
  url: string
  description: string | null
  jurisdiction: string | null
  source: string | null
  class: DocumentClass | null
  type: string | null
  work_ids: number[] | null
  status: WatchStatus
  disabled_at: string | null
  disabled_reason: string | null
  consecutive_failures: number
  paused_until: string | null
  created_at: string
  last_delivered_at: string | null
  starts_after: string
  endpoint_id: string
  public_key: string
  signature_scheme: 'v2a'
  /** The key the watch belongs to. */
  key_prefix: string
  /** Whether that key is revoked; a revoked key's watches send nothing. */
  key_revoked: boolean
}

export interface WatchCreate {
  key_prefix: string
  url: string
  description?: string
  jurisdiction?: string
  source?: string
  class?: DocumentClass
  type?: string
}

/** One field the API refused: `body.url`, with a message for people (English). */
export interface FieldError {
  location: string
  message: string
}
