<script setup lang="ts">
// AppShell's side nav: the product name, the sections, links out to the guides and the
// API reference, then who is signed in, the LanguageSwitch and Sign out. It stacks above
// the page below 640px.
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink, useRoute, useRouter } from 'vue-router'

import { api } from '@/api'
import type { Locale } from '@/i18n'
import { errorMessage } from '@/lib/errors'
import { session, setSession } from '@/lib/session'

import AppIcon from './AppIcon.vue'
import AppNotice from './AppNotice.vue'
import LanguageSwitch from './LanguageSwitch.vue'

const { t, locale } = useI18n()
const route = useRoute()
const router = useRouter()
const signingOut = ref(false)
const signOutFailure = ref<string | null>(null)

const items = [
  { name: 'overview', label: 'nav.overview' },
  { name: 'keys', label: 'nav.keys' },
  { name: 'usage', label: 'nav.usage' },
  { name: 'watches', label: 'nav.watches' },
] as const

/** The section a page belongs to: a new watch is under Watches. */
const SECTION: Record<string, string> = { 'watch-new': 'watches' }
const section = computed(() => SECTION[String(route.name)] ?? String(route.name))

async function signOut(): Promise<void> {
  if (signingOut.value) return
  signingOut.value = true
  signOutFailure.value = null
  try {
    await api.signOut()
  } catch (caught) {
    // Still signed in: say so, and keep the session rather than pretend it ended.
    signOutFailure.value = errorMessage(caught, t, locale.value as Locale)
    return
  } finally {
    signingOut.value = false
  }
  setSession(null)
  await router.push({ name: 'sign-in', query: { reason: 'signed-out' } })
}
</script>

<template>
  <header class="nav">
    <RouterLink :to="{ name: 'overview' }" class="nav__brand">{{ t('app.name') }}</RouterLink>
    <nav :aria-label="t('nav.label')" class="nav__main">
      <ul class="plain nav__list">
        <li v-for="item in items" :key="item.name">
          <RouterLink v-slot="{ href, navigate }" :to="{ name: item.name }" custom>
            <a
              :href="href"
              class="nav__link"
              :aria-current="section === item.name ? 'page' : undefined"
              @click="navigate"
            >{{ t(item.label) }}</a>
          </RouterLink>
        </li>
      </ul>
      <ul class="plain nav__list nav__out">
        <li>
          <a href="/guides/" class="nav__link">
            {{ t('nav.guides') }}<AppIcon name="external" :size="16" /><span class="visually-hidden">
              ({{ t('nav.external') }})</span
            >
          </a>
        </li>
        <li>
          <a href="/docs" class="nav__link">
            {{ t('nav.reference') }}<AppIcon name="external" :size="16" /><span class="visually-hidden">
              ({{ t('nav.external') }})</span
            >
          </a>
        </li>
      </ul>
    </nav>
    <div class="nav__foot">
      <p class="type-caption secondary nav__who">
        {{ t('nav.signedInAs') }}
        <span class="nav__email" data-testid="signed-in-as">{{ session.account?.email }}</span>
      </p>
      <div class="nav__buttons">
        <LanguageSwitch />
        <button
          type="button"
          class="button button--quiet button--compact"
          :aria-busy="signingOut ? 'true' : undefined"
          @click="signOut"
        >
          {{ signingOut ? t('nav.signingOut') : t('nav.signOut') }}
        </button>
      </div>
      <AppNotice
        v-if="signOutFailure"
        kind="error"
        :title="t('nav.signOutFailed')"
        :body="signOutFailure"
        data-testid="sign-out-failed"
      />
    </div>
  </header>
</template>

<style scoped>
.nav {
  position: sticky;
  top: 0;
  height: 100vh;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: var(--space-6);
  padding: var(--space-8) var(--space-4);
  border-right: 1px solid var(--line);
  background: var(--canvas);
}

.nav__brand {
  padding: 0 var(--space-3);
  color: var(--ink);
  font-size: 17px;
  font-weight: 700;
  text-decoration: none;
}

.nav__main {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
}

.nav__list {
  display: flex;
  flex-direction: column;
  gap: 2px;
}

.nav__out {
  padding-top: var(--space-4);
  border-top: 1px solid var(--line);
}

.nav__link {
  display: flex;
  align-items: center;
  gap: var(--space-2);
  min-height: 40px;
  padding: var(--space-2) var(--space-3);
  border-radius: var(--radius-md);
  color: var(--ink-secondary);
  text-decoration: none;
}

.nav__link:hover {
  background: var(--tile);
}

.nav__link[aria-current='page'] {
  background: var(--tile);
  color: var(--ink);
  font-weight: 600;
}

.nav__foot {
  margin-top: auto;
  display: flex;
  flex-direction: column;
  gap: var(--space-3);
  padding: 0 var(--space-3);
}

.nav__who {
  display: flex;
  flex-direction: column;
}

.nav__email {
  color: var(--ink);
  overflow-wrap: anywhere;
}

.nav__buttons {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-2);
  align-items: center;
}

@media (max-width: 639px) {
  .nav {
    position: static;
    height: auto;
    gap: var(--space-3);
    padding: var(--space-4);
    border-right: 0;
    border-bottom: 1px solid var(--line);
  }

  .nav__brand {
    padding: 0;
  }

  .nav__main {
    gap: var(--space-2);
  }

  .nav__list {
    flex-direction: row;
    flex-wrap: wrap;
    gap: var(--space-1);
  }

  .nav__out {
    padding-top: var(--space-2);
  }

  .nav__foot {
    padding: 0;
    flex-direction: row;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
  }
}
</style>
