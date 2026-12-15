<script setup lang="ts">
// Overview: today's requests per active key against its quota, how many keys and
// watches there are, and where to learn the API.
import { computed, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink } from 'vue-router'

import { api } from '@/api'
import { ApiError } from '@/api/client'
import type { ApiKey, Watch } from '@/api/types'
import AppIcon from '@/components/AppIcon.vue'
import AppNotice from '@/components/AppNotice.vue'
import EmptyState from '@/components/EmptyState.vue'
import PageHeader from '@/components/PageHeader.vue'
import type { Locale } from '@/i18n'
import { errorNotice } from '@/lib/errors'
import { formatNumber, utcToday } from '@/lib/format'

const { t, locale } = useI18n()
const lang = computed(() => locale.value as Locale)
const n = (value: number) => formatNumber(value, lang.value)

const loading = ref(true)
const failure = ref<{ title: string; body: string } | null>(null)
const keys = ref<ApiKey[]>([])
const watches = ref<Watch[] | null>(null)
const today = ref<Record<string, number>>({})

const active = computed(() => keys.value.filter((key) => key.revoked_at === null))
const name = (key: ApiKey) => key.label || key.prefix

async function load(): Promise<void> {
  loading.value = true
  failure.value = null
  try {
    keys.value = await api.listKeys()
    const [watchList, ...usages] = await Promise.all([
      api.listWatches().catch((caught: unknown) => {
        // A server that cannot sign webhooks still shows everything else.
        if (caught instanceof ApiError && caught.type === 'webhooks-unavailable') return null
        throw caught
      }),
      ...active.value.map((key) => api.keyUsage(key.prefix, 1)),
    ])
    watches.value = watchList
    const day = utcToday()
    today.value = Object.fromEntries(
      usages.map((usage) => [usage.prefix, usage.days.find((d) => d.day === day)?.requests ?? 0]),
    )
  } catch (caught) {
    failure.value = errorNotice(caught, t, lang.value)
  } finally {
    loading.value = false
  }
}

onMounted(load)

/** The share of the quota used, 0 to 100, for the meter. */
function share(key: ApiKey): number {
  const used = today.value[key.prefix] ?? 0
  return Math.min(100, Math.round((used / Math.max(key.daily_quota, 1)) * 100))
}
</script>

<template>
  <div class="page">
    <PageHeader :title="t('overview.title')" :lead="t('overview.lead')" />

    <p v-if="loading" class="secondary" role="status">{{ t('overview.loading') }}</p>
    <AppNotice v-else-if="failure" kind="error" :title="failure.title" :body="failure.body" />

    <template v-else>
      <EmptyState v-if="!active.length" :title="t('keys.emptyTitle')" :text="t('keys.emptyText')">
        <RouterLink :to="{ name: 'keys', query: { create: '1' } }" class="button button--primary">
          {{ t('keys.create') }}
        </RouterLink>
      </EmptyState>

      <section v-else class="card" aria-labelledby="today-title">
        <div class="card__head">
          <h2 id="today-title" class="type-title-2">{{ t('overview.todayTitle') }}</h2>
          <p class="type-caption secondary">{{ t('overview.todayFacts') }}</p>
        </div>
        <ul class="plain today">
          <li v-for="key in active" :key="key.prefix" class="today__row" data-testid="today-row">
            <RouterLink :to="{ name: 'usage', params: { prefix: key.prefix } }" class="today__name">
              {{ name(key) }}
            </RouterLink>
            <p class="today__count">
              {{ t('overview.todayOf', { count: n(today[key.prefix] ?? 0), quota: n(key.daily_quota) }) }}
            </p>
            <svg class="meter" viewBox="0 0 100 6" preserveAspectRatio="none" aria-hidden="true" focusable="false">
              <rect class="meter__track" width="100" height="6" rx="3" />
              <rect class="meter__fill" :width="share(key)" height="6" rx="3" />
            </svg>
          </li>
        </ul>
      </section>

      <div class="tiles">
        <section class="card tile" aria-labelledby="keys-title">
          <h2 id="keys-title" class="type-title-3">{{ t('overview.keysTitle') }}</h2>
          <p class="type-title-2" data-testid="keys-count">
            {{ t('overview.keysCount', { n: n(active.length) }, active.length) }}
          </p>
          <RouterLink :to="{ name: 'keys' }">{{ t('overview.manageKeys') }}</RouterLink>
        </section>
        <section class="card tile" aria-labelledby="watches-title">
          <h2 id="watches-title" class="type-title-3">{{ t('overview.watchesTitle') }}</h2>
          <p v-if="watches" class="type-title-2" data-testid="watches-count">
            {{ t('overview.watchesCount', { n: n(watches.length) }, watches.length) }}
          </p>
          <p v-else class="secondary">{{ t('overview.watchesOff') }}</p>
          <RouterLink :to="{ name: 'watches' }">{{ t('overview.manageWatches') }}</RouterLink>
        </section>
      </div>

      <section class="card" aria-labelledby="learn-title">
        <h2 id="learn-title" class="type-title-2 card__head">{{ t('overview.learnTitle') }}</h2>
        <ul class="plain learn">
          <li>
            <a href="/guides/" class="type-title-3 learn__link">
              {{ t('overview.guidesLink') }}<AppIcon name="external" :size="16" /><span class="visually-hidden">
                ({{ t('nav.external') }})</span
              >
            </a>
            <p class="secondary">{{ t('overview.guidesText') }}</p>
          </li>
          <li>
            <a href="/docs" class="type-title-3 learn__link">
              {{ t('overview.referenceLink') }}<AppIcon name="external" :size="16" /><span class="visually-hidden">
                ({{ t('nav.external') }})</span
              >
            </a>
            <p class="secondary">{{ t('overview.referenceText') }}</p>
          </li>
        </ul>
      </section>
    </template>
  </div>
</template>

<style scoped>
.today {
  display: flex;
  flex-direction: column;
}

.today__row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  gap: var(--space-2) var(--space-4);
  padding: var(--space-4) 0;
  border-top: 1px solid var(--line);
}

.today__name {
  font-weight: 600;
}

.today__count {
  font-variant-numeric: tabular-nums;
}

.meter {
  grid-column: 1 / -1;
  width: 100%;
  height: 6px;
}

.meter__track {
  fill: var(--tile);
}

.meter__fill {
  fill: var(--chart-bar);
}

.tiles {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(16rem, 1fr));
  gap: var(--space-6);
}

.tile {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  align-items: flex-start;
}

.learn {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(16rem, 1fr));
  gap: var(--space-6);
}

.learn__link {
  display: inline-flex;
  gap: var(--space-1);
  align-items: center;
}
</style>
