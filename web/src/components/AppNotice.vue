<script setup lang="ts">
// Notice: info, error or done, told apart by icon and words as well as by edge.
// Info and done are role="status" (announced without moving focus); error is
// role="alert" and can take focus (`focus()`), as a failed form or action asks. Inside a
// region that is always there (LiveNotice), `live: false` leaves the role to that region.
import { useTemplateRef } from 'vue'

import AppIcon from './AppIcon.vue'

const props = withDefaults(
  defineProps<{ kind: 'info' | 'error' | 'done'; title: string; body?: string; live?: boolean }>(),
  { body: undefined, live: true },
)
const root = useTemplateRef<HTMLElement>('root')

defineExpose({ focus: () => root.value?.focus() })

const ICON = { info: 'info', error: 'error', done: 'check' } as const
</script>

<template>
  <div
    ref="root"
    class="notice"
    :class="`notice--${props.kind}`"
    :role="!live ? undefined : kind === 'error' ? 'alert' : 'status'"
    tabindex="-1"
    :data-testid="`notice-${kind}`"
  >
    <AppIcon :name="ICON[kind]" class="notice__icon" />
    <div class="notice__body">
      <p class="type-label notice__title">{{ title }}</p>
      <p v-if="body">{{ body }}</p>
      <slot />
    </div>
  </div>
</template>

<style scoped>
.notice {
  display: flex;
  gap: var(--space-3);
  padding: var(--space-4);
  border-radius: var(--radius-md);
  background: var(--tile);
  color: var(--ink);
}

.notice--error {
  background: var(--panel);
  border: 2px solid var(--error-ink);
  padding: calc(var(--space-4) - 2px);
}

.notice--error .notice__icon,
.notice--error .notice__title {
  color: var(--error-ink);
}

.notice__icon {
  margin-top: 1px;
}

.notice__body {
  display: flex;
  flex-direction: column;
  gap: var(--space-1);
  min-width: 0;
}

.notice__title {
  font-size: 15px;
}
</style>
