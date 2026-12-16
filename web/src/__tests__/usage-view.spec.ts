import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

import { api } from '@/api'
import type { ApiKey, KeyUsage } from '@/api/types'
import { i18n } from '@/i18n'
import UsageView from '@/views/UsageView.vue'

vi.mock('@/api', () => ({ api: { listKeys: vi.fn(), keyUsage: vi.fn() } }))

const key = (prefix: string, label: string): ApiKey => ({
  prefix,
  label,
  created_at: '2026-12-02T09:00:00Z',
  revoked_at: null,
  last_used: null,
  daily_quota: 1000,
})

function usage(prefix: string, requests: number): KeyUsage {
  return { prefix, daily_quota: 1000, days: [{ day: '2026-12-15', requests, throttled: 0 }] }
}

describe('UsageView', () => {
  // The fixture's usage is for 2026-12-15, and the view shows the count of the UTC day it
  // runs on: pin that day (Date only; timers and promises stay real).
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-12-15T12:00:00Z'))
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it('ignores a slow answer for a key the reader has already moved away from', async () => {
    i18n.global.locale.value = 'en'
    vi.mocked(api.listKeys).mockResolvedValue([key('aaaaaaaaaaaa', 'First'), key('bbbbbbbbbbbb', 'Second')])
    let answerFirst: (value: KeyUsage) => void = () => {}
    vi.mocked(api.keyUsage)
      .mockImplementationOnce(() => new Promise((resolve) => (answerFirst = resolve)))
      .mockResolvedValueOnce(usage('bbbbbbbbbbbb', 7))

    const router = createRouter({
      history: createMemoryHistory('/app/'),
      routes: [{ path: '/usage/:prefix?', name: 'usage', component: UsageView, props: true }],
    })
    await router.push('/usage/aaaaaaaaaaaa')
    await router.isReady()
    const wrapper = mount(UsageView, {
      props: { prefix: 'aaaaaaaaaaaa' },
      global: { plugins: [i18n, router] },
    })
    await flushPromises()

    // The reader picks the second key before the first key's usage arrives.
    await wrapper.setProps({ prefix: 'bbbbbbbbbbbb' })
    await flushPromises()
    answerFirst(usage('aaaaaaaaaaaa', 999))
    await flushPromises()

    const card = wrapper.find('[data-testid="usage-card"]')
    expect(card.text()).toContain('Second · 7 of 1,000 today')
    expect(card.text()).not.toContain('999')
    expect(wrapper.find('[role="status"]').exists()).toBe(false)
  })
})
