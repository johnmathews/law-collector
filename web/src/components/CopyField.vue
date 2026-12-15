<script setup lang="ts">
// A value to copy (a key, an endpoint id): shown whole in mono on a tile box, selectable
// in one click, with a Copy button. The result is announced in a status line; when the
// clipboard refuses, the value is selected so the reader can copy it themselves.
import { ref, useTemplateRef } from 'vue'

import AppIcon from './AppIcon.vue'

const props = defineProps<{
  id: string
  label: string
  value: string
  copyLabel: string
  copiedText: string
  failedText: string
}>()
const status = ref<'copied' | 'failed' | null>(null)
const output = useTemplateRef<HTMLElement>('output')

function selectValue(): void {
  const selection = window.getSelection()
  if (!output.value || !selection) return
  const range = document.createRange()
  range.selectNodeContents(output.value)
  selection.removeAllRanges()
  selection.addRange(range)
}

async function copy(): Promise<void> {
  try {
    await navigator.clipboard.writeText(props.value)
    status.value = 'copied'
  } catch {
    selectValue()
    status.value = 'failed'
  }
}
</script>

<template>
  <div class="copy">
    <p :id="`${id}-label`" class="type-label">{{ label }}</p>
    <div class="copy__row">
      <!-- A plain element, not <output>: an output is a live region, and a key must not be read out unasked. -->
      <code :id="id" ref="output" class="copy__value" data-testid="copy-value">{{ value }}</code>
      <button type="button" class="button button--secondary" @click="copy">
        <AppIcon name="copy" />{{ copyLabel }}
      </button>
    </div>
    <p class="type-caption copy__status" role="status">
      <template v-if="status === 'copied'"><AppIcon name="check" :size="16" />{{ copiedText }}</template>
      <template v-else-if="status === 'failed'">{{ failedText }}</template>
    </p>
  </div>
</template>

<style scoped>
.copy {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
}

.copy__row {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-3);
  align-items: center;
}

.copy__value {
  display: block;
  flex: 1 1 18rem;
  min-width: 0;
  padding: var(--space-3);
  border-radius: var(--radius-md);
  background: var(--tile);
  color: var(--ink);
  font-family: var(--font-mono);
  font-size: 15px;
  line-height: 24px;
  overflow-wrap: anywhere;
  user-select: all;
}

.copy__status {
  display: flex;
  gap: var(--space-2);
  align-items: center;
  color: var(--ink);
  min-height: 20px;
}
</style>
