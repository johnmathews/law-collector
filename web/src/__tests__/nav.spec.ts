import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { createMemoryHistory, createRouter } from 'vue-router'

import { api } from '@/api'
import { ApiError } from '@/api/client'
import AppNav from '@/components/AppNav.vue'
import { i18n } from '@/i18n'
import { session, setSession } from '@/lib/session'

vi.mock('@/api', () => ({ api: { signOut: vi.fn() } }))

const SESSION = {
  account: { email: 'demo@example.com', username: 'demo', display_name: null, created_at: '2026-12-01T10:00:00Z' },
  csrf_token: 'csrf',
  expires_at: '2026-12-29T10:00:00Z',
  limits: { max_keys: 10 },
}

async function mountNav() {
  const page = { template: '<p>page</p>' }
  const router = createRouter({
    history: createMemoryHistory('/app/'),
    routes: ['overview', 'keys', 'usage', 'watches', 'sign-in'].map((name) => ({
      path: name === 'overview' ? '/' : `/${name}`,
      name,
      component: page,
    })),
  })
  await router.push('/keys')
  await router.isReady()
  const wrapper = mount(AppNav, { attachTo: document.body, global: { plugins: [i18n, router] } })
  return { wrapper, router }
}

afterEach(() => {
  setSession(null)
  document.body.innerHTML = ''
})

describe('AppNav', () => {
  it('keeps the session and says so when signing out fails', async () => {
    i18n.global.locale.value = 'en'
    setSession(SESSION)
    vi.mocked(api.signOut).mockRejectedValueOnce(new ApiError(503, 'service-unavailable', ''))
    const { wrapper, router } = await mountNav()
    await wrapper.find('button.button--quiet').trigger('click')
    await flushPromises()

    const notice = wrapper.find('[data-testid="sign-out-failed"]')
    expect(notice.attributes('role')).toBe('alert')
    expect(notice.text()).toContain("We couldn't sign you out")
    expect(notice.text()).toMatch(/briefly unavailable/)
    expect(session.account?.email).toBe('demo@example.com')
    expect(router.currentRoute.value.name).toBe('keys')
  })

  it('signs out and goes to sign-in when the API ends the session', async () => {
    i18n.global.locale.value = 'en'
    setSession(SESSION)
    vi.mocked(api.signOut).mockResolvedValueOnce(undefined)
    const { wrapper, router } = await mountNav()
    await wrapper.find('button.button--quiet').trigger('click')
    await flushPromises()
    expect(session.account).toBeNull()
    expect(router.currentRoute.value.fullPath).toBe('/sign-in?reason=signed-out')
    expect(wrapper.find('[data-testid="sign-out-failed"]').exists()).toBe(false)
  })
})
