<script setup lang="ts">
// SignIn: a headline of what law-collector is, and the card with email and password.
import { computed, nextTick, ref, useTemplateRef } from 'vue'
import { useI18n } from 'vue-i18n'
import { useRoute, useRouter } from 'vue-router'

import { api } from '@/api'
import AppNotice from '@/components/AppNotice.vue'
import TextField from '@/components/TextField.vue'
import type { Locale } from '@/i18n'
import { errorNotice } from '@/lib/errors'
import { setSession } from '@/lib/session'
import { checkSignIn, type Problems } from '@/lib/validation'
import { safeNext } from '@/router'

const { t, locale } = useI18n()
const route = useRoute()
const router = useRouter()

const email = ref('')
const password = ref('')
const busy = ref(false)
const failure = ref<{ title: string; body: string } | null>(null)
const problems = ref<Problems<'email' | 'password'>>({})
const notice = useTemplateRef<InstanceType<typeof AppNotice>>('notice')

const reason = computed(() => {
  if (route.query.reason === 'expired') return { title: t('signIn.expiredTitle'), body: t('signIn.expired') }
  if (route.query.reason === 'signed-out') return { title: t('signIn.signedOutTitle'), body: t('signIn.signedOut') }
  return null
})

async function submit(): Promise<void> {
  if (busy.value) return
  failure.value = null
  problems.value = checkSignIn(email.value, password.value)
  if (Object.keys(problems.value).length) {
    document.getElementById(problems.value.email ? 'email' : 'password')?.focus()
    return
  }
  busy.value = true
  try {
    const session = await api.signIn(email.value.trim(), password.value)
    setSession(session)
    password.value = ''
    await router.replace(safeNext(route.query.next) ?? { name: 'overview' })
  } catch (caught) {
    // Never say which of the two was wrong; keep the email, clear the password.
    failure.value = errorNotice(caught, t, locale.value as Locale)
    password.value = ''
    await nextTick()
    notice.value?.focus()
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div class="sign-in">
    <div class="sign-in__intro">
      <h1 class="type-display sign-in__headline" tabindex="-1">{{ t('signIn.headline') }}</h1>
      <p class="type-body-large secondary">{{ t('signIn.lead') }}</p>
    </div>
    <section class="card sign-in__card" aria-labelledby="sign-in-title">
      <h2 id="sign-in-title" class="type-title-2">{{ t('signIn.title') }}</h2>
      <AppNotice v-if="reason && !failure" kind="info" :title="reason.title" :body="reason.body" />
      <AppNotice v-if="failure" ref="notice" kind="error" :title="failure.title" :body="failure.body" />
      <form class="sign-in__form" novalidate @submit.prevent="submit">
        <TextField
          id="email"
          v-model="email"
          :label="t('signIn.email')"
          type="email"
          inputmode="email"
          autocomplete="username"
          :spellcheck="false"
          :error="problems.email ? t(problems.email.key) : undefined"
        />
        <TextField
          id="password"
          v-model="password"
          :label="t('signIn.password')"
          type="password"
          autocomplete="current-password"
          :error="problems.password ? t(problems.password.key) : undefined"
        />
        <button type="submit" class="button button--primary sign-in__submit" :aria-busy="busy ? 'true' : undefined">
          {{ busy ? t('signIn.submitting') : t('signIn.submit') }}
        </button>
      </form>
      <p class="type-caption secondary">{{ t('signIn.help') }}</p>
    </section>
  </div>
</template>

<style scoped>
.sign-in {
  width: min(960px, 100%);
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-10) var(--space-12);
  align-items: flex-start;
}

.sign-in__intro {
  flex: 1 1 22rem;
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
  padding-top: var(--space-6);
}

.sign-in__card {
  flex: 1 1 22rem;
  max-width: 28rem;
  display: flex;
  flex-direction: column;
  gap: var(--space-5);
}

.sign-in__form {
  display: flex;
  flex-direction: column;
  gap: var(--space-5);
}

.sign-in__submit {
  width: 100%;
}

@media (max-width: 639px) {
  .sign-in {
    gap: var(--space-6);
  }

  .sign-in__intro {
    padding-top: 0;
  }

  .sign-in__headline {
    font-size: 32px;
    line-height: 38px;
  }

  .sign-in__card {
    max-width: none;
  }
}
</style>
