import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

import { api } from '@/api'
import type { ApiKey, Watch } from '@/api/types'
import { i18n } from '@/i18n'
import { stopReason } from '@/lib/watches'
import WatchesView from '@/views/WatchesView.vue'

vi.mock('@/api', () => ({ api: { listKeys: vi.fn(), listWatches: vi.fn(), deleteWatch: vi.fn() } }))

const KEY: ApiKey = {
  prefix: 'k3v9qz2m8h1t',
  label: null,
  created_at: '2026-12-02T09:00:00Z',
  revoked_at: null,
  last_used: null,
  daily_quota: 1000,
}

const WATCH = {
  id: 42,
  url: 'https://hooks.example.com/law',
  description: 'Rent law',
  jurisdiction: 'NL',
  source: null,
  class: null,
  type: null,
  work_ids: null,
  status: 'active',
  disabled_at: null,
  disabled_reason: null,
  paused_until: null,
  last_delivered_at: null,
  created_at: '2026-12-10T09:00:00Z',
  endpoint_id: 'ep_abc',
  public_key: 'whpk_abc=',
  key_prefix: KEY.prefix,
  key_revoked: false,
} as unknown as Watch

// The reasons src/lawc/webhooks/delivery.py writes, as the API returns them.
const GONE =
  'Disabled on 2026-12-12: https://hooks.example.com/law answered 410 Gone, which asks Constanto to stop sending. Create a new watch to start again.'
const FAILING =
  'Disabled on 2026-12-12: every request to https://hooks.example.com/law failed for about three days (all 8 attempts of delivery 9; the last: timeout) Fix the receiver, then create a new watch and catch up from GET /v1/changes.'
const CRASHED =
  'Disabled on 2026-12-12: none of the 8 attempts of delivery 9 to https://hooks.example.com/law succeeded (the last did not finish: Constanto stopped while sending it). Fix the receiver, then create a new watch and catch up from GET /v1/changes.'

// A watch that stopped before the product was renamed keeps the reason stored that day.
const before = (reason: string) => reason.replace('Constanto', 'law-collector')

async function mountWatches(path = '/watches') {
  const router = createRouter({
    history: createMemoryHistory('/app/'),
    routes: [
      { path: '/watches', name: 'watches', component: WatchesView },
      { path: '/watches/new', name: 'watch-new', component: { template: '<p>new</p>' } },
      { path: '/keys', name: 'keys', component: { template: '<p>keys</p>' } },
    ],
  })
  await router.push(path)
  await router.isReady()
  const wrapper = mount(WatchesView, { attachTo: document.body, global: { plugins: [i18n, router] } })
  await flushPromises()
  return { wrapper, router }
}

beforeEach(() => {
  i18n.global.locale.value = 'en'
  vi.mocked(api.listKeys).mockReset().mockResolvedValue([KEY])
  vi.mocked(api.listWatches).mockReset().mockResolvedValue([WATCH])
})

afterEach(() => {
  document.body.innerHTML = ''
  i18n.global.locale.value = 'en'
})

describe('stopReason', () => {
  it('recognises the reasons the API writes, and anything else as other', () => {
    expect(stopReason(GONE)).toBe('gone')
    expect(stopReason(FAILING)).toBe('failing')
    expect(stopReason(CRASHED)).toBe('failing')
    expect(stopReason('Something new.')).toBe('other')
    expect(stopReason(null)).toBe('other')
  })

  it('recognises a reason stored before the product was renamed', () => {
    expect(before(GONE)).toContain('asks law-collector to stop sending')
    expect(stopReason(before(GONE))).toBe('gone')
    expect(stopReason(before(FAILING))).toBe('failing')
    expect(before(CRASHED)).toContain('law-collector stopped while sending it')
    expect(stopReason(before(CRASHED))).toBe('failing')
  })
})

describe('WatchesView', () => {
  it('says why a watch stopped in the reader language, never the API English', async () => {
    i18n.global.locale.value = 'nl'
    vi.mocked(api.listWatches).mockResolvedValue([
      { ...WATCH, id: 1, status: 'disabled', disabled_at: '2026-12-12T08:00:00Z', disabled_reason: GONE },
      { ...WATCH, id: 2, status: 'disabled', disabled_at: '2026-12-12T08:00:00Z', disabled_reason: FAILING },
      { ...WATCH, id: 3, status: 'disabled', disabled_at: '2026-12-12T08:00:00Z', disabled_reason: 'Unknown.' },
      { ...WATCH, id: 4, status: 'disabled', disabled_at: '2026-12-12T08:00:00Z', disabled_reason: before(GONE) },
    ] as Watch[])
    const { wrapper } = await mountWatches()
    const rows = wrapper.findAll('[data-testid="watch-row"]').map((row) => row.text())
    expect(rows[0]).toContain('Je URL antwoordde 410 Gone')
    expect(rows[1]).toContain('Elk verzoek aan je URL mislukte ongeveer drie dagen lang.')
    expect(rows[2]).toContain('We sturen niet meer naar deze URL.')
    expect(rows[3]).toContain('Je URL antwoordde 410 Gone')
    expect(wrapper.text()).not.toContain('Disabled on')
    expect(wrapper.text()).not.toContain('Unknown.')
  })

  it('announces a new watch once, in the region that was already there, then drops ?created=', async () => {
    const { wrapper, router } = await mountWatches('/watches?created=42')
    const region = wrapper.find('[data-testid="live-notice"]')
    expect(region.attributes('role')).toBe('status')
    expect(region.text()).toContain('Watch created')
    expect(wrapper.find('[data-testid="verify"]').attributes('open')).toBeDefined()
    expect(router.currentRoute.value.fullPath).toBe('/watches')
  })

  it('keeps the status region empty when there is nothing to say', async () => {
    const { wrapper } = await mountWatches()
    expect(wrapper.find('[data-testid="live-notice"]').text()).toBe('')
    expect(wrapper.find('[data-testid="verify"]').attributes('open')).toBeUndefined()
  })
})
