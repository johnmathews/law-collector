<script setup lang="ts">
// Usage: one key's requests per UTC day over the last 30 days (UsageChart), with a key
// select above the chart when there are several. /usage alone shows the newest active key.
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink, useRouter } from 'vue-router'

import { api } from '@/api'
import type { ApiKey, KeyUsage } from '@/api/types'
import AppNotice from '@/components/AppNotice.vue'
import EmptyState from '@/components/EmptyState.vue'
import PageHeader from '@/components/PageHeader.vue'
import UsageChart from '@/components/UsageChart.vue'
import type { Locale } from '@/i18n'
import { errorNotice } from '@/lib/errors'
import { formatNumber, utcToday } from '@/lib/format'

const props = defineProps<{ prefix?: string }>()
const { t, locale } = useI18n()
const lang = computed(() => locale.value as Locale)
const router = useRouter()

const loading = ref(true)
const failure = ref<{ title: string; body: string } | null>(null)
const keys = ref<ApiKey[] | null>(null)
const usage = ref<KeyUsage | null>(null)
const picked = ref(props.prefix ?? '')

const key = computed(() => keys.value?.find((k) => k.prefix === props.prefix) ?? null)
const name = (k: ApiKey) => k.label || k.prefix
const options = computed(() =>
  (keys.value ?? []).map((k) => ({
    value: k.prefix,
    label: `${name(k)} (lawc_${k.prefix})${k.revoked_at ? ` · ${t('usage.revokedOption')}` : ''}`,
  })),
)
const refused = computed(() => usage.value?.days.reduce((sum, d) => sum + d.throttled, 0) ?? 0)
const todayCount = computed(() => usage.value?.days.find((d) => d.day === utcToday())?.requests ?? 0)

/** The key /usage shows by default: the newest active key, else the newest key. */
function defaultKey(list: ApiKey[]): ApiKey | undefined {
  const sorted = [...list].sort((a, b) => b.created_at.localeCompare(a.created_at))
  return sorted.find((k) => k.revoked_at === null) ?? sorted[0]
}

// Each load gets a number; a response that comes back after a newer load started (the
// reader picked another key meanwhile) is dropped, so a slow answer never shows under
// the wrong key.
let latest = 0

async function load(): Promise<void> {
  const mine = ++latest
  const prefix = props.prefix
  loading.value = true
  failure.value = null
  usage.value = null
  try {
    keys.value ??= await api.listKeys()
    if (mine !== latest) return
    if (!prefix) {
      const first = defaultKey(keys.value)
      if (first) await router.replace({ name: 'usage', params: { prefix: first.prefix } })
      return
    }
    const answer = await api.keyUsage(prefix, 30)
    if (mine !== latest) return
    usage.value = answer
  } catch (caught) {
    if (mine === latest) failure.value = errorNotice(caught, t, lang.value)
  } finally {
    if (mine === latest) loading.value = false
  }
}

watch(
  () => props.prefix,
  (prefix) => {
    picked.value = prefix ?? ''
    void load()
  },
  { immediate: true },
)

function show(): void {
  if (picked.value && picked.value !== props.prefix) {
    void router.push({ name: 'usage', params: { prefix: picked.value } })
  }
}
</script>

<template>
  <div class="page">
    <PageHeader :title="t('usage.title')" :lead="t('usage.lead')" />

    <AppNotice v-if="failure" kind="error" :title="failure.title" :body="failure.body" />

    <EmptyState v-else-if="keys && !keys.length" :title="t('usage.noKeysTitle')" :text="t('usage.noKeysText')">
      <RouterLink :to="{ name: 'keys', query: { create: '1' } }" class="button button--primary">
        {{ t('keys.create') }}
      </RouterLink>
    </EmptyState>

    <template v-else>
      <form v-if="keys && keys.length > 1" class="picker" @submit.prevent="show">
        <div class="field picker__field">
          <label for="usage-key" class="type-label">{{ t('usage.pickKey') }}</label>
          <select id="usage-key" v-model="picked" class="input">
            <option v-for="option in options" :key="option.value" :value="option.value">{{ option.label }}</option>
          </select>
        </div>
        <button type="submit" class="button button--secondary">{{ t('usage.show') }}</button>
      </form>

      <AppNotice
        v-if="refused > 0"
        kind="info"
        :title="t('usage.refusedTitle')"
        :body="t('usage.refusedText', { n: formatNumber(refused, lang) }, refused)"
      />

      <section class="card" aria-labelledby="chart-title" data-testid="usage-card">
        <div class="card__head">
          <h2 id="chart-title" class="type-title-2">{{ t('usage.chartTitle') }}</h2>
          <p v-if="key && usage" class="type-caption secondary">
            {{
              t('usage.facts', {
                name: name(key),
                count: formatNumber(todayCount, lang),
                quota: formatNumber(usage.daily_quota, lang),
              })
            }}
          </p>
        </div>
        <p v-if="loading" class="secondary" role="status">{{ t('usage.loading') }}</p>
        <template v-else-if="usage">
          <p v-if="key?.revoked_at" class="secondary revoked">{{ t('usage.revokedNote') }}</p>
          <UsageChart :days="usage.days" :quota="usage.daily_quota" />
        </template>
      </section>
    </template>
  </div>
</template>

<style scoped>
.picker {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-3);
  align-items: flex-end;
}

.picker__field {
  flex: 1 1 18rem;
  max-width: 30rem;
}

.revoked {
  margin-bottom: var(--space-4);
}
</style>
