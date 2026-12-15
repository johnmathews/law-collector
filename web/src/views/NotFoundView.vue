<script setup lang="ts">
import { useI18n } from 'vue-i18n'
import { RouterLink } from 'vue-router'

const { t } = useI18n()
</script>

<template>
  <div class="card not-found">
    <h1 class="title-1" tabindex="-1">{{ t('notFound.title') }}</h1>
    <p class="secondary">{{ t('notFound.text') }}</p>
    <RouterLink :to="{ name: 'overview' }" class="button button--primary">{{ t('notFound.action') }}</RouterLink>
  </div>
</template>

<style scoped>
.not-found {
  max-width: 32rem;
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
  align-items: flex-start;
}
</style>
