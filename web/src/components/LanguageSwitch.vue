<script setup lang="ts">
// LanguageSwitch: EN and NL as two pressed-or-not buttons in a pill. Each carries its
// language's own name in that language; the choice applies at once and is kept in this
// browser (localStorage).
import { useI18n } from 'vue-i18n'

import { LOCALES, setLocale, type Locale } from '@/i18n'

const { t, locale } = useI18n()
const NAMES: Record<Locale, string> = { en: 'English', nl: 'Nederlands' }
</script>

<template>
  <div class="switch" role="group" :aria-label="t('lang.label')">
    <button
      v-for="code in LOCALES"
      :key="code"
      type="button"
      class="switch__option"
      :lang="code"
      :aria-pressed="locale === code ? 'true' : 'false'"
      @click="setLocale(code)"
    >
      {{ code.toUpperCase() }}<span class="visually-hidden"> {{ NAMES[code] }}</span>
    </button>
  </div>
</template>

<style scoped>
.switch {
  display: inline-flex;
  padding: 2px;
  gap: 2px;
  border: 1px solid var(--control-border);
  border-radius: var(--radius-full);
  background: var(--panel);
}

.switch__option {
  min-width: 40px;
  min-height: 32px;
  padding: 0 var(--space-3);
  border: 0;
  border-radius: var(--radius-full);
  background: transparent;
  color: var(--ink-secondary);
  font-family: var(--font-sans);
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
}

.switch__option:hover {
  background: var(--tile);
}

.switch__option[aria-pressed='true'] {
  background: var(--ink);
  color: var(--on-ink);
}
</style>
