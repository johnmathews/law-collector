// Who is signed in, and the account's limits. Loaded once at start-up (GET
// /app/api/session), set by the sign-in, cleared by the sign-out or when the API says the
// session ended.
import { reactive } from 'vue'

import { api } from '@/api'
import type { Account, Limits, Session } from '@/api/types'

export const session = reactive<{ account: Account | null; limits: Limits | null; loaded: boolean }>({
  account: null,
  limits: null,
  loaded: false,
})

export async function loadSession(): Promise<void> {
  if (session.loaded) return
  try {
    setSession(await api.currentSession())
  } catch {
    // The API could not be reached; the sign-in page says so when it is tried.
    setSession(null)
  }
}

export function setSession(value: Session | null): void {
  session.account = value?.account ?? null
  session.limits = value?.limits ?? null
  session.loaded = true
}
