// Shared steps for the end-to-end tests: the theme switch, the accessibility audit, the
// phone-width check and the screenshots (adapted from the design system's a11y template).
import { mkdirSync } from 'node:fs'
import { join } from 'node:path'

import AxeBuilder from '@axe-core/playwright'
import { expect, type Page, type PlaywrightWorkerArgs } from '@playwright/test'

export const SETTLE_MS = 400 // longer than the slowest transition (button colours, 120ms)
export const WIDTHS = [1280, 375] as const
export const THEMES = ['light', 'dark'] as const

export const EMAIL = process.env.LAWC_E2E_EMAIL ?? 'demo@example.com'
export const PASSWORD = process.env.LAWC_E2E_PASSWORD ?? 'demo-password'
const SHOTS = process.env.LAWC_E2E_SHOTS ?? join(import.meta.dirname, '..', 'test-results', 'shots')

/** tokens.css puts dark on `.dark` (design_preview.py's default selector). */
export async function setTheme(page: Page, theme: (typeof THEMES)[number]): Promise<void> {
  await page.evaluate((on) => document.documentElement.classList.toggle('dark', on), theme === 'dark')
  await page.waitForTimeout(SETTLE_MS)
}

/** Serious and critical WCAG 2 A/AA findings on the page as it stands. */
async function seriousViolations(page: Page): Promise<string[]> {
  const { violations } = await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']).analyze()
  return violations
    .filter((v) => v.impact === 'serious' || v.impact === 'critical')
    .map((v) => `${v.id} (${v.impact}): ${v.nodes.map((n) => n.target.join(' ')).join(', ')}`)
}

/**
 * Checks one screen in both themes at both widths: no serious or critical axe finding, no
 * sideways scroll on a phone, and a full-page screenshot of each of the four.
 */
export async function audit(page: Page, name: string): Promise<void> {
  mkdirSync(SHOTS, { recursive: true })
  for (const theme of THEMES) {
    await setTheme(page, theme)
    for (const width of WIDTHS) {
      await page.setViewportSize({ width, height: width === 375 ? 812 : 900 })
      await page.waitForTimeout(SETTLE_MS)
      expect(await seriousViolations(page), `${name}, ${theme}, ${width}px`).toEqual([])
      if (width === 375) {
        const fits = await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)
        expect(fits, `${name} scrolls sideways at 375px in ${theme}`).toBe(true)
      }
      await page.screenshot({ path: join(SHOTS, `${name}-${width}-${theme}.png`), fullPage: true })
    }
  }
  await setTheme(page, 'light')
  await page.setViewportSize({ width: 1280, height: 900 })
}

/** Records every CSP violation and uncaught error, to assert there were none. */
export function watchConsole(page: Page): string[] {
  const problems: string[] = []
  page.on('console', (message) => {
    const text = message.text()
    if (message.type() === 'error' && !/status of 40[134]|status of 409|status of 422/.test(text)) problems.push(text)
    if (/Content Security Policy/i.test(text)) problems.push(text)
  })
  page.on('pageerror', (error) => problems.push(error.message))
  return problems
}

/** Revokes every key labelled "e2e …" and deletes its watches, through the app's own API. */
export async function cleanUp(playwright: PlaywrightWorkerArgs['playwright'], baseURL: string): Promise<void> {
  const api = await playwright.request.newContext({ baseURL })
  try {
    const signIn = await api.post('/app/api/session', { data: { email: EMAIL, password: PASSWORD } })
    if (!signIn.ok()) return
    const headers = { 'X-CSRF-Token': (await signIn.json()).csrf_token as string }
    type Key = { prefix: string; label: string | null; revoked_at: string | null }
    const keys = ((await (await api.get('/app/api/keys')).json()) as { data: Key[] }).data
    const stale = new Set(keys.filter((k) => k.label?.startsWith('e2e ') && !k.revoked_at).map((k) => k.prefix))
    const watches = await api.get('/app/api/watches')
    if (watches.ok()) {
      for (const watch of ((await watches.json()) as { data: { id: number; key_prefix: string }[] }).data) {
        if (stale.has(watch.key_prefix)) await api.delete(`/app/api/watches/${watch.id}`, { headers })
      }
    }
    for (const prefix of stale) await api.delete(`/app/api/keys/${prefix}`, { headers })
    await api.delete('/app/api/session', { headers })
  } finally {
    await api.dispose()
  }
}
