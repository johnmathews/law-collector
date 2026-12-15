// The app's pages, under /app/ (history mode; the API answers index.html for any path
// that is not a file, docs/web-app.md §9). Every page but the sign-in needs a session.
import { createRouter, createWebHistory, type RouteLocationRaw } from 'vue-router'

import { session, loadSession } from '@/lib/session'
import KeysView from '@/views/KeysView.vue'
import NotFoundView from '@/views/NotFoundView.vue'
import OverviewView from '@/views/OverviewView.vue'
import SignInView from '@/views/SignInView.vue'
import UsageView from '@/views/UsageView.vue'
import WatchNewView from '@/views/WatchNewView.vue'
import WatchesView from '@/views/WatchesView.vue'

declare module 'vue-router' {
  interface RouteMeta {
    /** The message key of the page's title. */
    title?: string
    /** Reachable without a session. */
    public?: boolean
  }
}

/** Only a path inside the app may be a `next`: never another origin (`//evil.example`). */
export function safeNext(next: unknown): string | null {
  return typeof next === 'string' && next.startsWith('/') && !next.startsWith('//') ? next : null
}

export const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  routes: [
    { path: '/', name: 'overview', component: OverviewView, meta: { title: 'overview.title' } },
    { path: '/sign-in', name: 'sign-in', component: SignInView, meta: { title: 'signIn.title', public: true } },
    { path: '/keys', name: 'keys', component: KeysView, meta: { title: 'keys.title' } },
    {
      path: '/usage/:prefix?',
      name: 'usage',
      component: UsageView,
      props: true,
      meta: { title: 'usage.title' },
    },
    { path: '/watches', name: 'watches', component: WatchesView, meta: { title: 'watches.title' } },
    { path: '/watches/new', name: 'watch-new', component: WatchNewView, meta: { title: 'watchNew.title' } },
    {
      path: '/:pathMatch(.*)*',
      name: 'not-found',
      component: NotFoundView,
      meta: { title: 'notFound.title', public: true },
    },
  ],
})

router.beforeEach(async (to): Promise<RouteLocationRaw | true> => {
  await loadSession()
  if (to.name === 'sign-in' && session.account) return { name: 'overview' }
  if (!to.meta.public && !session.account) {
    return { name: 'sign-in', query: to.fullPath === '/' ? {} : { next: to.fullPath } }
  }
  return true
})
