<script setup lang="ts">
// The two values a receiver checks our signatures with (docs/webhooks.md §5), and the
// few lines of Python that do it. Code is shown as text, never translated.
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'

import type { Watch } from '@/api/types'

import AppIcon from './AppIcon.vue'
import CopyField from './CopyField.vue'

const props = defineProps<{ watch: Watch }>()
const { t } = useI18n()

const snippet = computed(
  () =>
    `from standardwebhooks import WebhookAsymmetric\n\n` +
    `verifier = WebhookAsymmetric(\n    "${props.watch.endpoint_id}",\n    ["${props.watch.public_key}"],\n)\n` +
    `event = verifier.verify(raw_body, request_headers)`,
)
</script>

<template>
  <div class="verify">
    <p class="secondary">{{ t('watches.verify.text') }}</p>
    <CopyField
      :id="`endpoint-${watch.id}`"
      :label="t('watches.verify.endpointId')"
      :value="watch.endpoint_id"
      :copy-label="t('watches.verify.copyEndpointId')"
      :copied-text="t('keys.reveal.copied')"
      :failed-text="t('keys.reveal.copyFailed')"
    />
    <CopyField
      :id="`public-key-${watch.id}`"
      :label="t('watches.verify.publicKey')"
      :value="watch.public_key"
      :copy-label="t('watches.verify.copyPublicKey')"
      :copied-text="t('keys.reveal.copied')"
      :failed-text="t('keys.reveal.copyFailed')"
    />
    <p :id="`verify-example-${watch.id}`" class="type-label">{{ t('watches.verify.example') }}</p>
    <!-- Code keeps its lines: on a phone the block scrolls sideways, so the keyboard can reach it. -->
    <pre
      class="type-code verify__code"
      lang="en"
      role="region"
      tabindex="0"
      :aria-labelledby="`verify-example-${watch.id}`"
    ><code>{{ snippet }}</code></pre>
    <a href="/guides/webhooks/" class="verify__guide">
      {{ t('watches.verify.guide') }}<AppIcon name="external" :size="16" /><span class="visually-hidden">
        ({{ t('nav.external') }})</span
      >
    </a>
  </div>
</template>

<style scoped>
.verify {
  display: flex;
  flex-direction: column;
  gap: var(--space-4);
}

.verify__code {
  margin: 0;
  padding: var(--space-4);
  border-radius: var(--radius-md);
  background: var(--tile);
  white-space: pre;
  overflow-x: auto;
  max-width: 100%;
}

.verify__guide {
  display: inline-flex;
  gap: var(--space-1);
  align-items: center;
  align-self: flex-start;
}
</style>
