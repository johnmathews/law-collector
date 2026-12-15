<script setup lang="ts">
// A done (or info) Notice for the result of an action on the page, such as a revoke.
// Screen readers announce a change inside a live region that is already there, not a
// region inserted with its text in it, so this role="status" region is always in the
// page, empty until there is something to say, and the Notice is put inside it.
import AppNotice from './AppNotice.vue'

defineProps<{ notice: { title: string; body: string } | null; kind?: 'done' | 'info' }>()
</script>

<template>
  <div class="live-notice" role="status" data-testid="live-notice">
    <AppNotice v-if="notice" :kind="kind ?? 'done'" :title="notice.title" :body="notice.body" :live="false" />
  </div>
</template>

<style scoped>
/* Empty, it takes no room: it cancels the page's gap above it, yet stays in the
   accessibility tree (never display: none), so what is put in it is announced. */
.live-notice:empty {
  margin-top: calc(-1 * var(--space-6));
}
</style>
