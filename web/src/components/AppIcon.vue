<script setup lang="ts">
// The app's few icons, drawn here (no icon library): 24px grid, 1.75px round strokes in
// currentColor, shown at 16 to 20px beside words. Decorative: the words carry the meaning.
withDefaults(defineProps<{ name: 'info' | 'error' | 'check' | 'copy' | 'external'; size?: number }>(), {
  size: 18,
})
</script>

<template>
  <svg
    class="icon"
    viewBox="0 0 24 24"
    :width="size"
    :height="size"
    fill="none"
    stroke="currentColor"
    stroke-width="1.75"
    stroke-linecap="round"
    stroke-linejoin="round"
    aria-hidden="true"
    focusable="false"
  >
    <template v-if="name === 'info'">
      <circle cx="12" cy="12" r="9" />
      <path d="M12 11v5.5" />
      <path d="M12 7.6v.1" />
    </template>
    <template v-else-if="name === 'error'">
      <circle cx="12" cy="12" r="9" />
      <path d="M12 7.5v5.5" />
      <path d="M12 16.4v.1" />
    </template>
    <path v-else-if="name === 'check'" d="M5 12.5l4.5 4.5L19 7.5" />
    <template v-else-if="name === 'copy'">
      <rect x="8.5" y="8.5" width="11" height="11" rx="2" />
      <path d="M15.5 8.5V6.5a2 2 0 0 0-2-2h-7a2 2 0 0 0-2 2v7a2 2 0 0 0 2 2h2" />
    </template>
    <template v-else>
      <path d="M14 5h5v5" />
      <path d="M19 5l-8 8" />
      <path d="M17 13.5V18a1.5 1.5 0 0 1-1.5 1.5h-9A1.5 1.5 0 0 1 5 18V8.5A1.5 1.5 0 0 1 6.5 7H11" />
    </template>
  </svg>
</template>

<style scoped>
.icon {
  flex: none;
}
</style>
