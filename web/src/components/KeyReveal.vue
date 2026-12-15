<script setup lang="ts">
// KeyReveal: the whole new key, shown this once. The key lives only in the parent's
// state while this shows; "Back to your keys" drops it. Never logged, stored or put in a URL.
import { onMounted, useTemplateRef } from 'vue'
import { useI18n } from 'vue-i18n'

import type { CreatedKey } from '@/api/types'

import AppIcon from './AppIcon.vue'
import CopyField from './CopyField.vue'

const props = defineProps<{ created: CreatedKey }>()
const emit = defineEmits<{ done: [] }>()
const { t } = useI18n()
const heading = useTemplateRef<HTMLElement>('heading')

onMounted(() => heading.value?.focus())
</script>

<template>
  <section class="card reveal" aria-labelledby="reveal-title" data-testid="reveal">
    <h2 id="reveal-title" ref="heading" class="type-title-2" tabindex="-1">{{ t('keys.reveal.title') }}</h2>
    <p>{{ t('keys.reveal.text', { name: props.created.label || props.created.prefix }) }}</p>
    <pre class="type-code reveal__how"><code>Authorization: Bearer &lt;your key&gt;</code></pre>
    <CopyField
      id="new-key"
      :label="t('keys.reveal.field')"
      :value="created.key"
      :copy-label="t('keys.reveal.copy')"
      :copied-text="t('keys.reveal.copied')"
      :failed-text="t('keys.reveal.copyFailed')"
    />
    <p class="reveal__warning"><AppIcon name="info" />{{ t('keys.reveal.warning') }}</p>
    <div class="actions">
      <button type="button" class="button button--primary" @click="emit('done')">{{ t('keys.reveal.done') }}</button>
    </div>
  </section>
</template>

<style scoped>
.reveal {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
}

.reveal__how {
  margin: 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  color: var(--ink-secondary);
}

.reveal__warning {
  display: flex;
  gap: var(--space-2);
  align-items: flex-start;
  font-weight: 600;
}

.reveal__warning .icon {
  margin-top: 3px;
}
</style>
