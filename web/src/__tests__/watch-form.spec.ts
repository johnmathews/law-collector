import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

import { api } from '@/api'
import { ApiError } from '@/api/client'
import type { ApiKey } from '@/api/types'
import { i18n } from '@/i18n'
import WatchNewView from '@/views/WatchNewView.vue'

vi.mock('@/api', () => ({ api: { listKeys: vi.fn(), createWatch: vi.fn() } }))

const KEY: ApiKey = {
  prefix: 'k3v9qz2m8h1t',
  label: 'Compliance dashboard',
  created_at: '2026-12-02T09:00:00Z',
  revoked_at: null,
  last_used: null,
  daily_quota: 1000,
}

async function mountForm() {
  const router = createRouter({
    history: createMemoryHistory('/app/'),
    routes: [
      { path: '/watches/new', name: 'watch-new', component: WatchNewView },
      { path: '/watches', name: 'watches', component: { template: '<p>list</p>' } },
      { path: '/keys', name: 'keys', component: { template: '<p>keys</p>' } },
    ],
  })
  await router.push('/watches/new')
  await router.isReady()
  const wrapper = mount(WatchNewView, { attachTo: document.body, global: { plugins: [i18n, router] } })
  await flushPromises()
  return { wrapper, router }
}

beforeEach(() => {
  i18n.global.locale.value = 'en'
  vi.mocked(api.listKeys).mockReset().mockResolvedValue([KEY])
  vi.mocked(api.createWatch).mockReset()
})

afterEach(() => {
  document.body.innerHTML = ''
})

describe('WatchNewView', () => {
  it('preselects the only key, and lists every mistake as a link to its field before any request', async () => {
    const { wrapper } = await mountForm()
    expect((wrapper.find('#watch-key').element as HTMLSelectElement).value).toBe(KEY.prefix)
    await wrapper.find('#watch-url').setValue('http://hooks.example.com/law')
    await wrapper.find('form').trigger('submit')
    await flushPromises()

    expect(api.createWatch).not.toHaveBeenCalled()
    const summary = wrapper.find('[role="alert"]')
    expect(summary.text()).toContain('Check these details')
    expect(summary.find('a').attributes('href')).toBe('#watch-url')
    expect(document.activeElement).toBe(summary.element)
    expect(wrapper.find('#watch-url').attributes('aria-invalid')).toBe('true')
    expect(wrapper.find('#watch-url-error .visually-hidden').text()).toBe('Error:')
    expect(wrapper.find('#watch-url-error').text()).toContain('Enter a web address that starts with https://')
  })

  it('sends the trimmed form and goes back to the watches', async () => {
    vi.mocked(api.createWatch).mockResolvedValue({ id: 42 } as never)
    const { wrapper, router } = await mountForm()
    await wrapper.find('#watch-url').setValue(' https://hooks.example.com/law ')
    await wrapper.find('#watch-description').setValue('Rent law')
    await wrapper.find('#watch-jurisdiction').setValue('NL')
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    expect(api.createWatch).toHaveBeenCalledWith({
      key_prefix: KEY.prefix,
      url: 'https://hooks.example.com/law',
      description: 'Rent law',
      jurisdiction: 'NL',
      source: undefined,
      type: undefined,
    })
    expect(router.currentRoute.value.fullPath).toBe('/watches?created=42')
  })

  it("puts the API's refusal on the field it names, in the reader's language", async () => {
    vi.mocked(api.createWatch).mockRejectedValue(
      new ApiError(422, 'invalid-request', 'detail', [{ location: 'body.url', message: 'is not a URL law-collector sends webhooks to' }]),
    )
    i18n.global.locale.value = 'nl'
    const { wrapper } = await mountForm()
    await wrapper.find('#watch-url').setValue('https://10.0.0.1.example/law')
    await wrapper.find('form').trigger('submit')
    await flushPromises()
    expect(wrapper.find('#watch-url-error').text()).toContain('Vul een adres op het openbare internet in.')
  })
})
