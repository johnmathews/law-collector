<script setup lang="ts">
// EmptyState: what will appear here, in one line and one sentence, and the one action.
defineProps<{ title: string; text: string }>()
</script>

<template>
  <section class="card empty" data-testid="empty-state">
    <h2 class="type-title-2">{{ title }}</h2>
    <p class="secondary empty__text">{{ text }}</p>
    <div v-if="$slots.default" class="actions">
      <slot />
    </div>
  </section>
</template>

<style scoped>
.empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: var(--space-3);
  padding: var(--space-12) var(--space-6);
  text-align: center;
}

.empty__text {
  max-width: 44ch;
}

@media (max-width: 639px) {
  .empty {
    padding: var(--space-8) var(--space-5);
  }
}
</style>
