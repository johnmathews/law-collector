<script setup lang="ts">
// WatchForm: a key, the webhook URL, an optional description, and what to follow. The
// form checks the API's own limits first; a 422 maps onto the fields it names, in our
// words. Errors are listed at the top as links to their fields, and focus goes there.
// After a 201: back to the watches, with a done Notice and the signature details open.
import { computed, nextTick, onMounted, reactive, ref, useTemplateRef } from 'vue'
import { useI18n } from 'vue-i18n'
import { RouterLink, useRouter } from 'vue-router'

import { api } from '@/api'
import { ApiError } from '@/api/client'
import type { ApiKey } from '@/api/types'
import AppNotice from '@/components/AppNotice.vue'
import EmptyState from '@/components/EmptyState.vue'
import ErrorSummary from '@/components/ErrorSummary.vue'
import PageHeader from '@/components/PageHeader.vue'
import SelectField from '@/components/SelectField.vue'
import TextField from '@/components/TextField.vue'
import type { Locale } from '@/i18n'
import { errorMessage, errorNotice, fieldProblems } from '@/lib/errors'
import { checkWatch, watchBody, type Problems, type WatchField, type WatchForm } from '@/lib/validation'

const { t, locale } = useI18n()
const lang = computed(() => locale.value as Locale)
const router = useRouter()

const loading = ref(true)
const loadFailure = ref<{ title: string; body: string } | null>(null)
const off = ref(false)
const keys = ref<ApiKey[]>([])
const active = computed(() => keys.value.filter((key) => key.revoked_at === null))

const form = reactive<WatchForm>({ key_prefix: '', url: '', description: '', jurisdiction: '', source: '', type: '' })
const problems = ref<Problems<WatchField>>({})
const failure = ref<string | null>(null)
const busy = ref(false)
const summary = useTemplateRef<InstanceType<typeof ErrorSummary>>('summary')

const FIELDS: { field: WatchField; id: string; label: string }[] = [
  { field: 'key_prefix', id: 'watch-key', label: 'watchNew.key' },
  { field: 'url', id: 'watch-url', label: 'watchNew.url' },
  { field: 'description', id: 'watch-description', label: 'watchNew.description' },
  { field: 'jurisdiction', id: 'watch-jurisdiction', label: 'watchNew.jurisdiction' },
  { field: 'source', id: 'watch-source', label: 'watchNew.source' },
  { field: 'type', id: 'watch-type', label: 'watchNew.type' },
]

function fieldError(field: WatchField): string | undefined {
  const problem = problems.value[field]
  return problem ? t(problem.key, problem.params ?? {}) : undefined
}

const items = computed(() =>
  FIELDS.filter(({ field }) => problems.value[field]).map(({ field, id }) => ({ id, text: fieldError(field)! })),
)

const keyOptions = computed(() => [
  { value: '', label: t('watchNew.keyChoose') },
  ...active.value.map((key) => ({
    value: key.prefix,
    label: key.label ? `${key.label} (lawc_${key.prefix})` : `lawc_${key.prefix}`,
  })),
])
const jurisdictionOptions = computed(() => [
  { value: '', label: t('watchNew.any') },
  { value: 'NL', label: t('watchNew.jurisdictionNL') },
  { value: 'EU', label: t('watchNew.jurisdictionEU') },
])
const sourceOptions = computed(() => [
  { value: '', label: t('watchNew.any') },
  { value: 'nl_bwb', label: t('watchNew.sourceBWB') },
  { value: 'nl_op', label: t('watchNew.sourceOP') },
  { value: 'eu_cellar', label: t('watchNew.sourceCELLAR') },
])

onMounted(async () => {
  try {
    keys.value = await api.listKeys()
    if (active.value.length === 1) form.key_prefix = active.value[0]!.prefix
  } catch (caught) {
    loadFailure.value = errorNotice(caught, t, lang.value)
  } finally {
    loading.value = false
  }
})

async function showProblems(): Promise<void> {
  await nextTick()
  summary.value?.focus()
}

async function submit(): Promise<void> {
  if (busy.value) return
  failure.value = null
  problems.value = checkWatch(form)
  if (Object.keys(problems.value).length) {
    await showProblems()
    return
  }
  busy.value = true
  try {
    const watch = await api.createWatch(watchBody(form))
    await router.push({ name: 'watches', query: { created: String(watch.id) } })
  } catch (caught) {
    if (caught instanceof ApiError && caught.type === 'webhooks-unavailable') {
      off.value = true
      return
    }
    problems.value = fieldProblems(caught)
    failure.value = Object.keys(problems.value).length ? null : errorMessage(caught, t, lang.value)
    await showProblems()
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div class="page">
    <RouterLink :to="{ name: 'watches' }" class="back">{{ t('watchNew.back') }}</RouterLink>
    <PageHeader :title="t('watchNew.title')" :lead="t('watchNew.lead')" />

    <p v-if="loading" class="card secondary" role="status">{{ t('watches.loading') }}</p>
    <AppNotice v-else-if="loadFailure" kind="error" :title="loadFailure.title" :body="loadFailure.body" />
    <AppNotice v-else-if="off" kind="info" :title="t('watches.offTitle')" :body="t('watches.offText')" />
    <EmptyState v-else-if="!active.length" :title="t('watches.needKeyTitle')" :text="t('watches.needKeyText')">
      <RouterLink :to="{ name: 'keys', query: { create: '1' } }" class="button button--primary">
        {{ t('watches.needKeyAction') }}
      </RouterLink>
    </EmptyState>

    <form v-else class="card form" novalidate data-testid="watch-form" @submit.prevent="submit">
      <ErrorSummary
        v-if="items.length || failure"
        ref="summary"
        :title="items.length ? t('watchNew.summaryTitle') : t('errors.title')"
        :items="items"
        :body="failure ?? undefined"
      />
      <SelectField
        id="watch-key"
        v-model="form.key_prefix"
        :label="t('watchNew.key')"
        :hint="t('watchNew.keyHint')"
        :options="keyOptions"
        :error="fieldError('key_prefix')"
      />
      <TextField
        id="watch-url"
        v-model="form.url"
        type="url"
        inputmode="url"
        :label="t('watchNew.url')"
        :hint="t('watchNew.urlHint')"
        placeholder="https://hooks.example.com/law"
        :error="fieldError('url')"
        :spellcheck="false"
        mono
      />
      <TextField
        id="watch-description"
        v-model="form.description"
        :label="t('watchNew.description')"
        :hint="t('watchNew.descriptionHint')"
        :error="fieldError('description')"
        optional
      />
      <div class="follow">
        <fieldset>
          <legend class="type-title-3">{{ t('watchNew.followLegend') }}</legend>
          <p class="type-caption secondary follow__hint">{{ t('watchNew.followHint') }}</p>
          <div class="follow__fields">
            <SelectField
              id="watch-jurisdiction"
              v-model="form.jurisdiction"
              :label="t('watchNew.jurisdiction')"
              :options="jurisdictionOptions"
              :error="fieldError('jurisdiction')"
            />
            <SelectField
              id="watch-source"
              v-model="form.source"
              :label="t('watchNew.source')"
              :options="sourceOptions"
              :error="fieldError('source')"
            />
            <TextField
              id="watch-type"
              v-model="form.type"
              :label="t('watchNew.type')"
              :hint="t('watchNew.typeHint')"
              :error="fieldError('type')"
              :spellcheck="false"
              mono
              optional
            />
          </div>
        </fieldset>
      </div>
      <div class="actions">
        <button type="submit" class="button button--primary" :aria-busy="busy ? 'true' : undefined">
          {{ busy ? t('watchNew.submitting') : t('watchNew.submit') }}
        </button>
        <RouterLink :to="{ name: 'watches' }" class="button button--quiet">{{ t('app.cancel') }}</RouterLink>
      </div>
    </form>
  </div>
</template>

<style scoped>
.back {
  align-self: flex-start;
}

.form {
  display: flex;
  flex-direction: column;
  gap: var(--space-5);
  max-width: 44rem;
}

.follow {
  padding-top: var(--space-5);
  border-top: 1px solid var(--line);
}

.follow__hint {
  margin-top: var(--space-1);
}

.follow__fields {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(12rem, 1fr));
  gap: var(--space-5);
  margin-top: var(--space-4);
  align-items: start;
}

@media (max-width: 639px) {
  .follow__fields {
    grid-template-columns: minmax(0, 1fr);
  }
}
</style>
