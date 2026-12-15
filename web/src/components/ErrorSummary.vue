<script setup lang="ts">
// A form's errors at its top, each a link to its field; focus moves here on submit.
import { useTemplateRef } from 'vue'

import AppNotice from './AppNotice.vue'

defineProps<{ title: string; items: { id: string; text: string }[]; body?: string }>()
const notice = useTemplateRef<InstanceType<typeof AppNotice>>('notice')
defineExpose({ focus: () => notice.value?.focus() })

function go(id: string): void {
  document.getElementById(id)?.focus()
}
</script>

<template>
  <AppNotice ref="notice" kind="error" :title="title" :body="body">
    <ul v-if="items.length" class="summary">
      <li v-for="item in items" :key="item.id">
        <a :href="`#${item.id}`" @click.prevent="go(item.id)">{{ item.text }}</a>
      </li>
    </ul>
  </AppNotice>
</template>

<style scoped>
.summary {
  margin: var(--space-1) 0 0;
  padding-left: var(--space-5);
}

.summary a {
  color: var(--ink);
}
</style>
