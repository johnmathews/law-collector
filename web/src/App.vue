<script setup lang="ts">
// The frame: the signed-in shell (navigation and page), or the sign-in page's own frame.
// After each navigation the new page's heading takes focus, so keyboard and screen-reader
// users start at the top of the new page.
import { computed, nextTick, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterView, useRoute } from 'vue-router'

import AppNav from '@/components/AppNav.vue'
import LanguageSwitch from '@/components/LanguageSwitch.vue'
import { session } from '@/lib/session'

const { t, locale } = useI18n()
const route = useRoute()

const shell = computed(() => session.account !== null && route.name !== 'sign-in')

function setTitle(): void {
  const key = route.meta.title
  document.title = key ? `${t(key)} · ${t('app.name')}` : t('app.name')
}

let first = true
watch(
  () => route.fullPath,
  async () => {
    setTitle()
    if (first) {
      first = false
      return
    }
    await nextTick()
    document.querySelector<HTMLElement>('#main h1')?.focus()
  },
)
watch(locale, setTitle)

function skipToMain(event: MouseEvent): void {
  event.preventDefault()
  document.querySelector<HTMLElement>('#main')?.focus()
}
</script>

<template>
  <a class="skip-link" href="#main" @click="skipToMain">{{ t('nav.skip') }}</a>
  <div v-if="shell" class="shell">
    <AppNav />
    <main id="main" class="shell__main" tabindex="-1">
      <RouterView />
    </main>
  </div>
  <div v-else class="public">
    <header class="public__bar">
      <span class="public__brand">{{ t('app.name') }}</span>
      <div class="public__lang">
        <LanguageSwitch />
        <p class="type-caption secondary public__saved">{{ t('lang.saved') }}</p>
      </div>
    </header>
    <main id="main" class="public__main" tabindex="-1">
      <RouterView />
    </main>
  </div>
</template>

<style scoped>
.shell {
  min-height: 100vh;
  display: grid;
  grid-template-columns: 232px minmax(0, 1fr);
}

.shell__main {
  min-width: 0;
  padding: var(--space-10) var(--space-12);
}

.public {
  min-height: 100vh;
  display: flex;
  flex-direction: column;
}

.public__bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  padding: var(--space-3) var(--space-6);
  border-bottom: 1px solid var(--line);
}

.public__brand {
  font-weight: 700;
  font-size: 17px;
}

.public__lang {
  display: flex;
  align-items: center;
  gap: var(--space-3);
}

.public__main {
  flex: 1;
  display: flex;
  justify-content: center;
  align-items: flex-start;
  padding: var(--space-12) var(--space-6);
}

@media (max-width: 639px) {
  .public__saved {
    display: none;
  }
}

@media (max-width: 639px) {
  .shell {
    grid-template-columns: minmax(0, 1fr);
  }

  .shell__main {
    padding: var(--space-6) var(--space-4) var(--space-10);
  }

  .public__bar {
    padding: var(--space-2) var(--space-4);
  }

  .public__main {
    padding: var(--space-6) var(--space-4);
  }
}
</style>
