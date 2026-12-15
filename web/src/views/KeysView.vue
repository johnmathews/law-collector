<script setup lang="ts">
// API keys: the KeyList, the new-key form (in the page, not a dialog), the KeyReveal that
// shows a new key once, and the Dialog that confirms a revoke.
//
// The whole key exists only in `created` while the reveal shows. It is never stored,
// never put in the URL, and gone once the reader goes back to the keys or leaves the page.
import { computed, nextTick, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'

import { api } from '@/api'
import type { ApiKey, CreatedKey } from '@/api/types'
import AppNotice from '@/components/AppNotice.vue'
import ConfirmDialog from '@/components/ConfirmDialog.vue'
import EmptyState from '@/components/EmptyState.vue'
import KeyReveal from '@/components/KeyReveal.vue'
import LiveNotice from '@/components/LiveNotice.vue'
import PageHeader from '@/components/PageHeader.vue'
import TextField from '@/components/TextField.vue'
import type { Locale } from '@/i18n'
import { errorNotice } from '@/lib/errors'
import { formatDate, formatDay, formatNumber, utcToday } from '@/lib/format'
import { session } from '@/lib/session'
import { checkLabel } from '@/lib/validation'

const { t, locale } = useI18n()
const lang = computed(() => locale.value as Locale)
const route = useRoute()
const router = useRouter()

const loading = ref(true)
const failure = ref<{ title: string; body: string } | null>(null)
const keys = ref<ApiKey[]>([])
const done = ref<{ title: string; body: string } | null>(null)

const newestFirst = (a: ApiKey, b: ApiKey) => b.created_at.localeCompare(a.created_at)
const active = computed(() => keys.value.filter((key) => key.revoked_at === null).sort(newestFirst))
const revoked = computed(() => keys.value.filter((key) => key.revoked_at !== null).sort(newestFirst))
const ordered = computed(() => [...active.value, ...revoked.value])
// The API's own limit, from the session (`limits.max_keys`); it still refuses a key past it.
const maxKeys = computed(() => session.limits?.max_keys ?? null)
const atLimit = computed(() => maxKeys.value !== null && active.value.length >= maxKeys.value)

/** A key without a label goes by its prefix. */
const name = (key: { label: string | null; prefix: string }) => key.label || key.prefix

function lastUsed(key: ApiKey): string {
  if (!key.last_used) return t('keys.neverUsed')
  if (key.last_used === utcToday()) return t('keys.usedToday')
  return t('keys.lastUsed', { date: formatDay(key.last_used, lang.value) })
}

async function load(): Promise<void> {
  failure.value = null
  try {
    keys.value = await api.listKeys()
  } catch (caught) {
    failure.value = errorNotice(caught, t, lang.value)
  } finally {
    loading.value = false
  }
}

function focusTitle(): void {
  void nextTick(() => document.querySelector<HTMLElement>('#main h1')?.focus())
}

// --- create ----------------------------------------------------------------------- //

const formOpen = ref(false)
const label = ref('')
const labelError = ref<string | null>(null)
const createFailure = ref<{ title: string; body: string } | null>(null)
const creating = ref(false)
const created = ref<CreatedKey | null>(null)

async function openForm(): Promise<void> {
  if (atLimit.value) return
  label.value = ''
  labelError.value = null
  createFailure.value = null
  created.value = null
  done.value = null
  formOpen.value = true
  await nextTick()
  document.getElementById('key-label')?.focus()
}

function closeForm(): void {
  formOpen.value = false
  focusTitle()
}

async function create(): Promise<void> {
  if (creating.value) return
  const problem = checkLabel(label.value)
  labelError.value = problem ? t(problem.key, problem.params ?? {}) : null
  if (problem) {
    document.getElementById('key-label')?.focus()
    return
  }
  creating.value = true
  createFailure.value = null
  try {
    created.value = await api.createKey(label.value.trim() || null)
    formOpen.value = false
    await load()
  } catch (caught) {
    createFailure.value = errorNotice(caught, t, lang.value)
  } finally {
    creating.value = false
  }
}

function forgetKey(): void {
  created.value = null
  focusTitle()
}

// --- revoke ----------------------------------------------------------------------- //

const revoking = ref<ApiKey | null>(null)
const revokeOpen = ref(false)
const revokeBusy = ref(false)
const revokeFailure = ref<{ title: string; body: string } | null>(null)
let justRevoked = false

function askRevoke(key: ApiKey): void {
  revoking.value = key
  revokeFailure.value = null
  revokeOpen.value = true
}

async function revoke(): Promise<void> {
  const key = revoking.value
  if (!key) return
  revokeBusy.value = true
  revokeFailure.value = null
  try {
    await api.revokeKey(key.prefix)
    justRevoked = true
    revokeOpen.value = false
    done.value = { title: t('keys.revokedTitle'), body: t('keys.revokedText', { name: name(key) }) }
    if (created.value?.prefix === key.prefix) created.value = null
    await load()
  } catch (caught) {
    revokeFailure.value = errorNotice(caught, t, lang.value, t('keys.revokeDialog.failedTitle'))
  } finally {
    revokeBusy.value = false
  }
}

/** After a revoke the row's button is gone, so focus goes to the page title instead. */
function revokeClosedFocus(event: Event): void {
  if (!justRevoked) return
  justRevoked = false
  event.preventDefault()
  document.querySelector<HTMLElement>('#main h1')?.focus()
}

onMounted(async () => {
  await load()
  if (route.query.create) {
    await router.replace({ name: 'keys' })
    await openForm()
  }
})
</script>

<template>
  <div class="page">
    <PageHeader :title="t('keys.title')" :lead="t('keys.lead')">
      <template v-if="!loading && !failure && !formOpen && !created">
        <button
          type="button"
          class="button button--primary"
          :aria-disabled="atLimit ? 'true' : undefined"
          :aria-describedby="atLimit ? 'key-limit' : undefined"
          @click="openForm"
        >
          {{ t('keys.create') }}
        </button>
        <p v-if="atLimit" id="key-limit" class="type-caption secondary">
          {{ t('keys.limitReached', { n: formatNumber(maxKeys ?? 0, lang) }) }}
        </p>
      </template>
    </PageHeader>

    <LiveNotice :notice="done" />

    <KeyReveal v-if="created" :created="created" @done="forgetKey" />

    <section v-if="formOpen" class="card" aria-labelledby="new-key-title" data-testid="new-key">
      <div class="card__head">
        <h2 id="new-key-title" class="type-title-2">{{ t('keys.form.title') }}</h2>
        <p class="secondary">{{ t('keys.form.text') }}</p>
      </div>
      <form class="new-key" novalidate @submit.prevent="create">
        <AppNotice v-if="createFailure" kind="error" :title="createFailure.title" :body="createFailure.body" />
        <TextField
          id="key-label"
          v-model="label"
          :label="t('keys.form.name')"
          :hint="t('keys.form.nameHint')"
          :error="labelError ?? undefined"
          optional
        />
        <div class="actions">
          <button type="submit" class="button button--primary" :aria-busy="creating ? 'true' : undefined">
            {{ creating ? t('keys.form.submitting') : t('keys.form.submit') }}
          </button>
          <button type="button" class="button button--quiet" @click="closeForm">{{ t('app.cancel') }}</button>
        </div>
      </form>
    </section>

    <p v-if="loading" class="card secondary" role="status">{{ t('keys.loading') }}</p>
    <AppNotice v-else-if="failure" kind="error" :title="failure.title" :body="failure.body" />

    <template v-else>
      <EmptyState v-if="!keys.length && !formOpen && !created" :title="t('keys.emptyTitle')" :text="t('keys.emptyText')">
        <button type="button" class="button button--primary" @click="openForm">{{ t('keys.create') }}</button>
      </EmptyState>

      <section v-if="keys.length" class="card card--list" aria-labelledby="keys-title">
        <h2 id="keys-title" class="visually-hidden">{{ t('keys.listTitle') }}</h2>
        <ul class="plain keys">
          <li
            v-for="key in ordered"
            :key="key.prefix"
            class="key"
            :class="{ 'key--revoked': key.revoked_at }"
            :data-testid="key.revoked_at ? 'revoked-row' : 'key-row'"
          >
            <div class="key__name">
              <p class="type-title-3 key__label">{{ name(key) }}</p>
              <p class="type-code secondary">lawc_{{ key.prefix }}_…</p>
            </div>
            <ul class="plain key__facts type-caption secondary">
              <li>{{ t('keys.created', { date: formatDate(key.created_at, lang) }) }}</li>
              <li>{{ lastUsed(key) }}</li>
            </ul>
            <div class="key__action">
              <span v-if="key.revoked_at" class="pill secondary">
                {{ t('keys.revokedOn', { date: formatDate(key.revoked_at, lang) }) }}
              </span>
              <button
                v-else
                type="button"
                class="button button--quiet button--compact"
                :aria-label="t('keys.revokeName', { name: name(key) })"
                @click="askRevoke(key)"
              >
                {{ t('keys.revoke') }}
              </button>
            </div>
          </li>
        </ul>
      </section>
    </template>

    <ConfirmDialog
      v-model:open="revokeOpen"
      :title="t('keys.revokeDialog.title', { name: revoking ? name(revoking) : '' })"
      :description="t('keys.revokeDialog.text')"
      :confirm-label="t('keys.revokeDialog.confirm')"
      :busy-label="t('keys.revokeDialog.submitting')"
      :busy="revokeBusy"
      :error="revokeFailure"
      @confirm="revoke"
      @close-auto-focus="revokeClosedFocus"
    />
  </div>
</template>

<style scoped>
.new-key {
  display: flex;
  flex-direction: column;
  gap: var(--space-5);
}

/* The rows share the list's tracks (subgrid), so the facts start at the same x whether a
   row ends in a Revoke button or a wider Revoked pill. */
.keys {
  display: grid;
  grid-template-columns: minmax(10rem, 1.3fr) minmax(10rem, 1fr) auto;
  column-gap: var(--space-6);
}

.key {
  grid-column: 1 / -1;
  display: grid;
  grid-template-columns: subgrid;
  row-gap: var(--space-2);
  align-items: center;
  padding: var(--space-4) var(--space-5);
}

.key + .key {
  border-top: 1px solid var(--line);
}

.key__name {
  min-width: 0;
}

.key--revoked .key__label {
  color: var(--ink-secondary);
  font-weight: 500;
}

.key__facts {
  display: flex;
  flex-direction: column;
}

.key__action {
  display: flex;
  justify-content: flex-end;
}

@media (max-width: 559px) {
  .keys {
    grid-template-columns: minmax(0, 1fr);
  }

  .key {
    padding: var(--space-4);
  }

  .key__action {
    justify-content: flex-start;
  }

  .key__action .button {
    margin-left: calc(-1 * var(--space-3));
  }
}
</style>
