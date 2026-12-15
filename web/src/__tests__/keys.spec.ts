import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

import { api } from '@/api'
import { ApiError } from '@/api/client'
import type { ApiKey } from '@/api/types'
import { i18n } from '@/i18n'
import { setSession } from '@/lib/session'
import KeysView from '@/views/KeysView.vue'

vi.mock('@/api', () => ({
  api: { listKeys: vi.fn(), createKey: vi.fn(), revokeKey: vi.fn() },
}))

const SECRET = 'lawc_k3v9qz2m8h1t_s3cr3t-value-only-once'
const KEY: ApiKey = {
  prefix: 'k3v9qz2m8h1t',
  label: 'Compliance dashboard',
  created_at: '2026-12-02T09:00:00Z',
  revoked_at: null,
  last_used: null,
  daily_quota: 1000,
}

let wrapper: VueWrapper | null = null

async function mountKeys(path = '/keys'): Promise<VueWrapper> {
  const router = createRouter({
    history: createMemoryHistory('/app/'),
    routes: [{ path: '/keys', name: 'keys', component: KeysView }],
  })
  await router.push(path)
  await router.isReady()
  wrapper = mount(KeysView, { attachTo: document.body, global: { plugins: [i18n, router] } })
  await flushPromises()
  return wrapper
}

function button(name: string): HTMLButtonElement {
  const found = [...document.querySelectorAll('button')].find(
    (b) => (b.getAttribute('aria-label') ?? b.textContent?.trim()) === name,
  )
  if (!found) throw new Error(`no button "${name}"`)
  return found
}

async function createKey(label: string): Promise<void> {
  button('Create a key').click()
  await flushPromises()
  const input = document.querySelector<HTMLInputElement>('#key-label')!
  expect(document.activeElement).toBe(input)
  input.value = label
  input.dispatchEvent(new Event('input'))
  input.form!.dispatchEvent(new Event('submit', { cancelable: true }))
  await flushPromises()
}

beforeEach(() => {
  i18n.global.locale.value = 'en'
  vi.mocked(api.listKeys).mockReset().mockResolvedValue([])
  vi.mocked(api.createKey).mockReset()
  vi.mocked(api.revokeKey).mockReset()
})

afterEach(() => {
  setSession(null)
  wrapper?.unmount()
  wrapper = null
  document.body.innerHTML = ''
})

describe('KeysView', () => {
  it('offers one next step when there are no keys', async () => {
    const view = await mountKeys()
    expect(view.find('[data-testid="empty-state"]').text()).toContain('No keys yet')
    expect(view.find('[data-testid="empty-state"] button').text()).toBe('Create a key')
  })

  it('shows a new key once, with the warning, and forgets it on "Back to your keys"', async () => {
    vi.mocked(api.createKey).mockResolvedValue({ key: SECRET, prefix: KEY.prefix, label: KEY.label, daily_quota: 1000 })
    const view = await mountKeys()
    vi.mocked(api.listKeys).mockResolvedValue([KEY])

    await createKey('  Compliance dashboard ')

    expect(api.createKey).toHaveBeenCalledWith('Compliance dashboard')
    const reveal = view.find('[data-testid="reveal"]')
    expect(reveal.find('[data-testid="copy-value"]').text()).toBe(SECRET)
    expect(reveal.find('output').exists()).toBe(false)
    expect(reveal.text()).toContain("You won't see this key again.")
    expect(document.activeElement?.id).toBe('reveal-title')
    expect(view.find('[data-testid="new-key"]').exists()).toBe(false)
    // The list shows the prefix only, never the whole key.
    const row = view.find('[data-testid="key-row"]')
    expect(row.text()).toContain('lawc_k3v9qz2m8h1t_…')
    expect(row.text()).not.toContain(SECRET)

    button('Back to your keys').click()
    await flushPromises()
    expect(view.find('[data-testid="reveal"]').exists()).toBe(false)
    expect(document.body.innerHTML).not.toContain(SECRET)
  })

  it('does not show the key again after leaving the page and coming back', async () => {
    vi.mocked(api.createKey).mockResolvedValue({ key: SECRET, prefix: KEY.prefix, label: null, daily_quota: 1000 })
    await mountKeys()
    vi.mocked(api.listKeys).mockResolvedValue([KEY])
    await createKey('')
    expect(api.createKey).toHaveBeenCalledWith(null)
    expect(document.body.innerHTML).toContain(SECRET)

    wrapper!.unmount()
    wrapper = null
    document.body.innerHTML = ''
    const again = await mountKeys()
    expect(again.findAll('[data-testid="key-row"]')).toHaveLength(1)
    expect(document.body.innerHTML).not.toContain(SECRET)
  })

  it('checks the name length before asking the API', async () => {
    await mountKeys()
    await createKey('x'.repeat(101))
    expect(api.createKey).not.toHaveBeenCalled()
    expect(document.querySelector('#key-label-error')?.textContent).toContain('Use at most 100 characters.')
    expect(document.querySelector('#key-label')?.getAttribute('aria-invalid')).toBe('true')
  })

  it('shows a refused create in the form, in words', async () => {
    vi.mocked(api.createKey).mockRejectedValue(new ApiError(409, 'key-limit-reached', ''))
    await mountKeys()
    await createKey('one more')
    expect(document.querySelector('[role="alert"]')?.textContent).toContain('Revoke one you no longer use')
  })

  it("makes \"Create a key\" unavailable, with the reason, at the session's key limit", async () => {
    setSession({
      account: { email: 'demo@example.com', username: 'demo', display_name: null, created_at: KEY.created_at },
      csrf_token: 'csrf',
      expires_at: '2026-12-29T10:00:00Z',
      limits: { max_keys: 3 },
    })
    const three = Array.from({ length: 3 }, (_, i) => ({ ...KEY, prefix: `k${String(i).padStart(11, '0')}` }))
    vi.mocked(api.listKeys).mockResolvedValue(three)
    await mountKeys()
    const create = button('Create a key')
    expect(create.getAttribute('aria-disabled')).toBe('true')
    expect(document.getElementById(create.getAttribute('aria-describedby')!)?.textContent).toContain(
      'You have 3 keys, the most an account can have.',
    )
    create.click()
    await flushPromises()
    expect(document.querySelector('#key-label')).toBeNull()
  })

  it('revokes a key only after the confirmation, and keeps it listed as revoked', async () => {
    vi.mocked(api.listKeys).mockResolvedValue([KEY])
    vi.mocked(api.revokeKey).mockResolvedValue(undefined)
    const view = await mountKeys()
    button('Revoke key Compliance dashboard').click()
    await flushPromises()
    const dialog = document.querySelector('[data-testid="confirm-dialog"]')!
    expect(dialog.getAttribute('role')).toBe('alertdialog')
    expect(dialog.textContent).toContain('Revoke Compliance dashboard?')
    expect(dialog.textContent).toContain('Your other keys keep working.')
    expect(api.revokeKey).not.toHaveBeenCalled()
    // The status region is there, empty, before anything happens.
    const region = view.find('[data-testid="live-notice"]')
    expect(region.attributes('role')).toBe('status')
    expect(region.text()).toBe('')

    vi.mocked(api.listKeys).mockResolvedValue([{ ...KEY, revoked_at: '2026-12-15T10:00:00Z' }])
    button('Revoke key').click()
    await flushPromises()
    expect(api.revokeKey).toHaveBeenCalledWith(KEY.prefix)
    // The same region now holds the notice, which has no live role of its own.
    expect(view.find('[data-testid="live-notice"]').element).toBe(region.element)
    expect(region.text()).toContain('Compliance dashboard no longer works.')
    expect(view.find('[data-testid="notice-done"]').attributes('role')).toBeUndefined()
    expect(view.findAll('[data-testid="key-row"]')).toHaveLength(0)
    expect(view.find('[data-testid="revoked-row"]').text()).toContain('Revoked 15 December 2026')
  })
})
