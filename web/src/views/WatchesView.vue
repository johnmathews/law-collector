<script setup lang="ts">
// Watches: the WatchList (what each watch follows, where it sends, its key, its state in
// words), how to check our signature, and the Dialog that confirms a delete. After a new
// watch (`?created=<id>`) a done Notice names it and its signature details are open.
import { computed, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink, useRoute, useRouter } from 'vue-router'

import { api } from '@/api'
import { ApiError } from '@/api/client'
import type { ApiKey, Watch } from '@/api/types'
import AppIcon from '@/components/AppIcon.vue'
import AppNotice from '@/components/AppNotice.vue'
import ConfirmDialog from '@/components/ConfirmDialog.vue'
import EmptyState from '@/components/EmptyState.vue'
import LiveNotice from '@/components/LiveNotice.vue'
import PageHeader from '@/components/PageHeader.vue'
import VerifyDetails from '@/components/VerifyDetails.vue'
import type { Locale } from '@/i18n'
import { errorNotice } from '@/lib/errors'
import { formatDate, formatNumber, formatTime } from '@/lib/format'
import { STOP_TEXT, stopReason } from '@/lib/watches'

const { t, locale } = useI18n()
const lang = computed(() => locale.value as Locale)
const route = useRoute()
const router = useRouter()

const loading = ref(true)
const failure = ref<{ title: string; body: string } | null>(null)
const off = ref(false)
const watches = ref<Watch[]>([])
const keys = ref<ApiKey[]>([])
const done = ref<{ title: string; body: string } | null>(null)
const createdId = ref<number | null>(Number(route.query.created) || null)

const activeKeys = computed(() => keys.value.filter((key) => key.revoked_at === null))

function host(url: string): string {
  try {
    return new URL(url).host
  } catch {
    return url
  }
}

/** A watch without a description goes by its URL's host. */
const watchName = (watch: Watch) => watch.description || host(watch.url)

function filters(watch: Watch): string {
  const jurisdiction: Record<string, string> = { NL: t('watches.netherlands'), EU: t('watches.europeanUnion') }
  const source: Record<string, string> = {
    nl_bwb: t('watchNew.sourceBWB'),
    nl_op: t('watchNew.sourceOP'),
    eu_cellar: t('watchNew.sourceCELLAR'),
  }
  const parts = [
    watch.jurisdiction && (jurisdiction[watch.jurisdiction] ?? watch.jurisdiction),
    watch.source && (source[watch.source] ?? watch.source),
    watch.type ?? t('watches.everyType'),
    watch.work_ids && t('watches.works', { n: formatNumber(watch.work_ids.length, lang.value) }, watch.work_ids.length),
  ]
  return parts.filter(Boolean).join(' · ')
}

type State = 'active' | 'paused' | 'stopped'
function state(watch: Watch): State {
  if (watch.status !== 'active' || watch.key_revoked) return 'stopped'
  return watch.paused_until && new Date(watch.paused_until) > new Date() ? 'paused' : 'active'
}

async function load(): Promise<void> {
  loading.value = true
  failure.value = null
  off.value = false
  try {
    keys.value = await api.listKeys()
    watches.value = await api.listWatches()
    const made = watches.value.find((w) => w.id === createdId.value)
    if (made) done.value = { title: t('watches.createdTitle'), body: t('watches.createdText', { host: host(made.url) }) }
    // Said once: a reload or a shared link should not announce it again.
    if (route.query.created) await router.replace({ name: 'watches' })
  } catch (caught) {
    if (caught instanceof ApiError && caught.type === 'webhooks-unavailable') off.value = true
    else failure.value = errorNotice(caught, t, lang.value)
  } finally {
    loading.value = false
  }
}

onMounted(load)

// --- delete ----------------------------------------------------------------------- //

const deleting = ref<Watch | null>(null)
const deleteOpen = ref(false)
const deleteBusy = ref(false)
const deleteFailure = ref<{ title: string; body: string } | null>(null)
let justDeleted = false

function askDelete(watch: Watch): void {
  deleting.value = watch
  deleteFailure.value = null
  deleteOpen.value = true
}

async function remove(): Promise<void> {
  const watch = deleting.value
  if (!watch) return
  deleteBusy.value = true
  deleteFailure.value = null
  try {
    await api.deleteWatch(watch.id)
    justDeleted = true
    deleteOpen.value = false
    createdId.value = null
    done.value = { title: t('watches.deletedTitle'), body: t('watches.deletedText', { host: host(watch.url) }) }
    watches.value = watches.value.filter((w) => w.id !== watch.id)
  } catch (caught) {
    deleteFailure.value = errorNotice(caught, t, lang.value, t('watches.deleteDialog.failedTitle'))
  } finally {
    deleteBusy.value = false
  }
}

function deleteClosedFocus(event: Event): void {
  if (!justDeleted) return
  justDeleted = false
  event.preventDefault()
  document.querySelector<HTMLElement>('#main h1')?.focus()
}
</script>

<template>
  <div class="page">
    <PageHeader :title="t('watches.title')" :lead="t('watches.lead')">
      <RouterLink
        v-if="!loading && !failure && !off && activeKeys.length"
        :to="{ name: 'watch-new' }"
        class="button button--primary"
      >
        {{ t('watches.create') }}
      </RouterLink>
    </PageHeader>

    <LiveNotice :notice="done" />

    <p v-if="loading" class="card secondary" role="status">{{ t('watches.loading') }}</p>
    <AppNotice v-else-if="failure" kind="error" :title="failure.title" :body="failure.body" />
    <AppNotice v-else-if="off" kind="info" :title="t('watches.offTitle')" :body="t('watches.offText')" />

    <template v-else>
      <EmptyState
        v-if="!watches.length && !activeKeys.length"
        :title="t('watches.needKeyTitle')"
        :text="t('watches.needKeyText')"
      >
        <RouterLink :to="{ name: 'keys', query: { create: '1' } }" class="button button--primary">
          {{ t('watches.needKeyAction') }}
        </RouterLink>
      </EmptyState>
      <EmptyState v-else-if="!watches.length" :title="t('watches.emptyTitle')" :text="t('watches.emptyText')">
        <RouterLink :to="{ name: 'watch-new' }" class="button button--primary">{{ t('watches.create') }}</RouterLink>
      </EmptyState>

      <section v-else class="card card--list" aria-labelledby="watches-title">
        <h2 id="watches-title" class="visually-hidden">{{ t('watches.listTitle') }}</h2>
        <ul class="plain watches">
          <li v-for="watch in watches" :key="watch.id" class="watch" data-testid="watch-row">
            <div class="watch__main">
              <h3 class="type-title-3">{{ watchName(watch) }}</h3>
              <p class="type-code secondary watch__url">{{ watch.url }}</p>
              <p class="type-caption">{{ filters(watch) }}</p>
              <p class="type-caption secondary">
                {{ t('watches.key') }} <code class="type-code">lawc_{{ watch.key_prefix }}</code>
              </p>
            </div>
            <div class="watch__state">
              <template v-if="state(watch) === 'stopped'">
                <p class="watch__stopped">
                  <AppIcon name="error" :size="16" />
                  {{
                    watch.disabled_at
                      ? t('watches.stoppedOn', { date: formatDate(watch.disabled_at, lang) })
                      : t('watches.stopped')
                  }}
                </p>
                <p class="type-caption secondary">
                  {{ watch.key_revoked ? t('watches.keyRevoked') : t(STOP_TEXT[stopReason(watch.disabled_reason)]) }}
                </p>
              </template>
              <template v-else>
                <span class="pill">{{ state(watch) === 'paused' ? t('watches.paused') : t('watches.active') }}</span>
                <p class="type-caption secondary">
                  <template v-if="state(watch) === 'paused'">
                    {{ t('watches.pausedText', { time: formatTime(watch.paused_until!, lang) }) }}
                  </template>
                  <template v-else-if="watch.last_delivered_at">
                    {{ t('watches.lastSent', { date: formatDate(watch.last_delivered_at, lang) }) }}
                  </template>
                  <template v-else>{{ t('watches.nothingSent') }}</template>
                </p>
              </template>
            </div>
            <div class="watch__action">
              <button
                type="button"
                class="button button--quiet button--compact"
                :aria-label="t('watches.deleteName', { name: watchName(watch) })"
                @click="askDelete(watch)"
              >
                {{ t('watches.delete') }}
              </button>
            </div>
            <details class="watch__verify" :open="watch.id === createdId" data-testid="verify">
              <summary>{{ t('watches.verify.toggle') }}</summary>
              <VerifyDetails :watch="watch" />
            </details>
          </li>
        </ul>
      </section>
    </template>

    <ConfirmDialog
      v-model:open="deleteOpen"
      :title="t('watches.deleteDialog.title', { name: deleting ? watchName(deleting) : '' })"
      :description="t('watches.deleteDialog.text', { host: deleting ? host(deleting.url) : '' })"
      :confirm-label="t('watches.deleteDialog.confirm')"
      :busy-label="t('watches.deleteDialog.submitting')"
      :busy="deleteBusy"
      :error="deleteFailure"
      @confirm="remove"
      @close-auto-focus="deleteClosedFocus"
    />
  </div>
</template>

<style scoped>
/* The rows share the list's tracks (subgrid), so the columns line up across rows. */
.watches {
  display: grid;
  grid-template-columns: minmax(0, 1.6fr) minmax(10rem, 1fr) auto;
  column-gap: var(--space-6);
}

.watch {
  grid-column: 1 / -1;
  display: grid;
  grid-template-columns: subgrid;
  row-gap: var(--space-2);
  align-items: start;
  padding: var(--space-4) var(--space-5);
}

.watch + .watch {
  border-top: 1px solid var(--line);
}

.watch__main {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}

.watch__url {
  overflow-wrap: anywhere;
}

.watch__state {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  align-items: flex-start;
}

.watch__stopped {
  display: flex;
  gap: var(--space-2);
  align-items: center;
  color: var(--error-ink);
  font-weight: 600;
}

.watch__action {
  display: flex;
  justify-content: flex-end;
}

.watch__verify {
  grid-column: 1 / -1;
  min-width: 0;
}

.watch__verify summary {
  display: flex;
  align-items: center;
  min-height: 36px;
  color: var(--link);
  text-decoration: underline;
  text-underline-offset: 0.18em;
  cursor: pointer;
}

.watch__verify[open] summary {
  margin-bottom: var(--space-3);
}

@media (max-width: 599px) {
  .watches {
    grid-template-columns: minmax(0, 1fr);
  }

  .watch {
    padding: var(--space-4);
  }

  .watch__action {
    justify-content: flex-start;
  }

  .watch__action .button {
    margin-left: calc(-1 * var(--space-3));
  }
}
</style>
