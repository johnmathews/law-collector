<script setup lang="ts">
// The page header: the title, one sentence of what the page is for, and the page's one
// primary action at the right. The title takes focus after each navigation (App.vue).
defineProps<{ title: string; lead?: string }>()
</script>

<template>
  <header class="page-header">
    <div class="page-header__text">
      <h1 class="type-title-1 page-header__title" tabindex="-1">{{ title }}</h1>
      <p v-if="lead" class="type-body-large secondary">{{ lead }}</p>
    </div>
    <div v-if="$slots.default" class="page-header__actions">
      <slot />
    </div>
  </header>
</template>

<style scoped>
.page-header {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-end;
  gap: var(--space-4);
}

.page-header__text {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  max-width: 38rem;
}

.page-header__actions {
  display: flex;
  flex-direction: column;
  align-items: flex-end;
  gap: var(--space-2);
  max-width: 22rem;
}

@media (max-width: 639px) {
  .page-header__title {
    font-size: 26px;
    line-height: 32px;
  }

  .page-header__actions {
    align-items: flex-start;
  }
}
</style>
